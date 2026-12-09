# Workflows and script behaviour

All scripts live in `${CLAUDE_PLUGIN_ROOT}/scripts/`. Writers are dry runs until `--yes`.

## skillhub-setup.sh

`[--registry URL] [--skills-repo URL] [--checkout PATH] [--signing-key PATH] [--yes]`

1. Checks `node`, `npm` and the `agents-store` CLI.
2. With `--yes`: installs the CLI with `npm install -g agents-store@^0.2.0` when it is missing and writes the config (the old one is kept as `skillhub.json.bak.<timestamp>`).
3. Reports the signing key of the publish (`signingKey` of the config, or `--signing-key`): present with its fingerprint, missing, or not configured. When present it prints the line for the library administrator, `<label> namespaces="git" <public key>`; otherwise how to create a key. It never creates a key, and `--yes` keeps an existing `signingKey` when it rewrites the config.
4. Prints how to store a key: `agents-store auth set <key> --registry <registry>`. The script refuses a key as an argument (exit 2). Do not use `agents-store login`: in 0.2.0 its device flow can hang when no token is stored.
5. Only after `--yes` wrote the config: runs `agents-store whoami --registry <registry>`, read-only. A dry run makes no registry call. A failure means no valid key is stored yet.

The registry must be an `https://` URL. The rollback line restores the previous config (`mv -- <backup> <config>`, or `rm -- <config>` for a first setup); a CLI installed by the run is removed separately with `npm uninstall -g agents-store`.

## skillhub-publish.sh

`<skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names] [--allow-files] [--overwrite-newer]`

| Step | Detail |
|---|---|
| Signing key | `signingKey` of the config must be a usable SSH key; without one `--yes` refuses before it clones, commits or pushes anything (the dry run prints "--yes will refuse") |
| Validate | `SKILL.md` with frontmatter `name` and `description` (CRLF accepted); name matches `^[a-z0-9][a-z0-9._-]{0,63}$`; no symlinks; no secret-looking files unless `--allow-files` |
| Checkout | cloned into `checkout` when missing, else `git pull --ff-only`; refused when its `origin` differs from `skillsRepo`, when it has uncommitted changes, is not on `main`, has an upstream other than `origin/main`, or is ahead of origin (an earlier publish was never pushed) - the recovery line is `git -C <checkout> reset --hard origin/main` |
| Shelf | defaults to `shared` from `shelves.json`; must be the shared shelf or one of `clients` |
| Guard | on the shared shelf, a client shelf name in the skill text (whole word, case-insensitive, text files only) stops the run with exit 3. It catches slips; it is not a security boundary |
| Compare | the new tree is compared with HEAD through a scratch index: CHANGE lists every added (A), modified (M) and deleted (D) file name and mode changes. The PRECHECK shows the last commit on the folder; when it is newer than the source's `installedAt` and the content differs, `--yes` needs `--overwrite-newer` |
| Copy | `skills/<shelf>/<name>/` is replaced from a staging copy; only `.skillhub/metadata.json` and `.git` are left out |
| Apply | commit `feat(skills): <shelf>/<name>` (or `--message`) with `git -c gpg.format=ssh -c user.signingkey=<key> commit -S`; the signature is verified against an allowed-signers file made from the key's public half in a private temporary folder, and when it does not verify the local commit is undone and nothing is pushed; then `git push origin HEAD:main`; a rejected push triggers one `git pull --rebase` (which signs and is verified again) and a second push; a conflict or a second failure aborts, prints the recovery line and exits 1 |

Exit codes: `0` ok (also "nothing to publish"), `1` error or conflict, `2` usage, `3` client-name guard.

Rollback of a publish is a new signed commit that reverts it: `git -C <checkout> -c gpg.format=ssh -c user.signingkey=<key> revert -S --no-edit <sha> && git -C <checkout> push origin HEAD:main` (printed with the real hash and key after `--yes`; an unsigned revert would be refused by the server). A version that already reached the registry stays there: the timer publishes the reverted content as a newer version, and an old one is removed only with `agents-store skill remove <shelf>/<skill> --remote`.

## skillhub-sync.sh

`[--yes] [--dir PROJECT] [--force] [--no-preview] [--only ENTRY]`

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

**The preview.** In the dry run, when a key is available (`AGENTS_STORE_REGISTRY` with `AGENTS_STORE_TOKEN`, or `SKILLHUB_REGISTRY` with `SKILLHUB_TOKEN`, or the login stored by `agents-store auth set`), every `add` and `update` entry is downloaded into a private temporary folder (mode 700, removed on every way out, never inside the project) and the CHANGE block shows under it the version that would be installed, the files added, removed and changed against the installed copy (the CLI's `.skillhub/` marker folder is ignored) and a unified diff of the changed and added text files, capped at `SKILLHUB_DIFF_LINES` lines per skill (default 200; the rest is counted as "... N more lines"). Binary files, symlinks and files over 256 KB are only named (the big ones with size and sha256), file names are shown escaped, and text from the download is stripped of control, C1 and bidi characters and masked; executable files and `scripts/` files are always listed by name even where the cap cuts the diff, and a marker that is a symlink is never read (version shown as `?`). The diff cap can hide later files: the lists are complete, the diff is not. The CLI runs with a throwaway `HOME` inside that folder, so this machine's inventory `~/.skillhub/inventory.json` is never written; the key goes only into that process's environment (a stored login is copied in as the one token of the registry in use). Without a key: one line, "preview: skipped, it needs a key", and the plan as before. `--no-preview` keeps the dry run offline; a failed download is "preview unavailable" and the plan goes on. With `--yes` the previous folder of every added or replaced skill is snapshotted in the same kind of folder first, and the same summary and diff of what was actually installed are printed after the CLI ran.

`--only <entry>` syncs one entry of the list (the add script uses it). Library skills that are installed but not listed are reported, never removed. Exit `1` when any skill failed, was blocked or conflicted.

The ROLLBACK line undoes only this run: `rm -r --` of the folders it created and `git -C <project> checkout --` of the folders it replaced. It never cleans the whole `.claude/skills`; a project that is not a git repository cannot restore replaced folders.

## skillhub-add.sh

`<shelf>/<skill>[@version] [--dir PROJECT] [--yes]` - updates the list (sorted, unique; the same skill with a new version replaces the old entry; the same skill folder from another shelf is refused), copies the previous list to `.agents-store-skills.json.bak.<timestamp>`, then runs the sync for that one entry (`--only`). The rollback line restores the backup (`mv --`) or removes a new file (`rm --`).

## skillhub-status.sh

`[--dir PROJECT]` - read-only. Prints the config, `whoami` against the configured registry, each listed skill with installed version, local changes (hash comparison), the update check (`skill update <coord> --check`) for skills that follow the latest, a pin label for pinned ones, and unlisted library skills.
