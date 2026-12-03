# Workflows and script behaviour

All scripts live in `${CLAUDE_PLUGIN_ROOT}/scripts/`. Writers are dry runs until `--yes`.

## skillhub-setup.sh

`[--registry URL] [--skills-repo URL] [--checkout PATH] [--yes]`

1. Checks `node`, `npm` and the `agents-store` CLI.
2. With `--yes`: installs the CLI with `npm install -g agents-store@^0.2.0` when it is missing and writes the config (the old one is kept as `skillhub.json.bak.<timestamp>`).
3. Prints how to store a key: `agents-store auth set <key> --registry <registry>`. The script refuses a key as an argument (exit 2). Do not use `agents-store login`: in 0.2.0 its device flow can hang when no token is stored.
4. Only after `--yes` wrote the config: runs `agents-store whoami --registry <registry>`, read-only. A dry run makes no registry call. A failure means no valid key is stored yet.

The registry must be an `https://` URL. The rollback line restores the previous config (`mv -- <backup> <config>`, or `rm -- <config>` for a first setup); a CLI installed by the run is removed separately with `npm uninstall -g agents-store`.

## skillhub-publish.sh

`<skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names] [--allow-files] [--overwrite-newer]`

| Step | Detail |
|---|---|
| Validate | `SKILL.md` with frontmatter `name` and `description` (CRLF accepted); name matches `^[a-z0-9][a-z0-9._-]{0,63}$`; no symlinks; no secret-looking files unless `--allow-files` |
| Checkout | cloned into `checkout` when missing, else `git pull --ff-only`; refused when its `origin` differs from `skillsRepo`, when it has uncommitted changes, is not on `main`, has an upstream other than `origin/main`, or is ahead of origin (an earlier publish was never pushed) - the recovery line is `git -C <checkout> reset --hard origin/main` |
| Shelf | defaults to `shared` from `shelves.json`; must be the shared shelf or one of `clients` |
| Guard | on the shared shelf, a client shelf name in the skill text (whole word, case-insensitive, text files only) stops the run with exit 3. It catches slips; it is not a security boundary |
| Compare | the new tree is compared with HEAD through a scratch index: CHANGE lists every added (A), modified (M) and deleted (D) file name and mode changes. The PRECHECK shows the last commit on the folder; when it is newer than the source's `installedAt` and the content differs, `--yes` needs `--overwrite-newer` |
| Copy | `skills/<shelf>/<name>/` is replaced from a staging copy; only `.skillhub/metadata.json` and `.git` are left out |
| Apply | commit `feat(skills): <shelf>/<name>` (or `--message`), `git push origin HEAD:main`; a rejected push triggers one `git pull --rebase` and a second push; a conflict or a second failure aborts, prints the recovery line and exits 1 |

Exit codes: `0` ok (also "nothing to publish"), `1` error or conflict, `2` usage, `3` client-name guard.

Rollback of a publish is a new commit that reverts it: `git -C <checkout> revert --no-edit <sha> && git -C <checkout> push origin HEAD:main` (printed with the real hash after `--yes`). A version that already reached the registry stays there: the timer publishes the reverted content as a newer version, and an old one is removed only with `agents-store skill remove <shelf>/<skill> --remote`.

## skillhub-sync.sh

`[--yes] [--dir PROJECT] [--force] [--only ENTRY]`

One rule for every replace: an installed folder is replaced only if its files still match the per-file hashes in `.skillhub/metadata.json` (same algorithm as the CLI: sha256 of every file except the marker itself). A marker without hashes proves nothing and counts as edited.

| Situation | Call |
|---|---|
| not installed | `skill add <coord> --scope project --agent claude-code [--version v]` |
| unpinned, in this machine's inventory | `skill update <coord> --agent claude-code --dir <project>/.claude/skills` (the CLI refuses local edits itself) |
| pinned to another version, unchanged | `skill add <coord> --scope project --agent claude-code --version v --force` |
| marker present but not in the inventory (came with git clone), unchanged | `skill add <coord> ... --force`, logged "re-installed: not in this machine's inventory" |
| any of the above but edited | blocked: "local changes — publish them or re-run with --force"; with `--force` the call carries `--force` |
| already at the pinned version | nothing |
| folder without marker, or marker of another shelf | conflict, never touched, exit 1 |
| two entries with the same skill name on different shelves | refused before anything runs |

`--only <entry>` syncs one entry of the list (the add script uses it). Library skills that are installed but not listed are reported, never removed. Exit `1` when any skill failed, was blocked or conflicted.

The ROLLBACK line undoes only this run: `rm -r --` of the folders it created and `git -C <project> checkout --` of the folders it replaced. It never cleans the whole `.claude/skills`; a project that is not a git repository cannot restore replaced folders.

## skillhub-add.sh

`<shelf>/<skill>[@version] [--dir PROJECT] [--yes]` - updates the list (sorted, unique; the same skill with a new version replaces the old entry; the same skill folder from another shelf is refused), copies the previous list to `.agents-store-skills.json.bak.<timestamp>`, then runs the sync for that one entry (`--only`). The rollback line restores the backup (`mv --`) or removes a new file (`rm --`).

## skillhub-status.sh

`[--dir PROJECT]` - read-only. Prints the config, `whoami` against the configured registry, each listed skill with installed version, local changes (hash comparison), the update check (`skill update <coord> --check`) for skills that follow the latest, a pin label for pinned ones, and unlisted library skills.
