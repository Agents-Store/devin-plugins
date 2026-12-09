# Scenario: when the script says no

## The client-name guard (exit 3)

John Doe publishes `invoice-helper` to the shared shelf. Its `SKILL.md` contains the sentence "Originally built for Acme-Corp".

```
refused: the skill text names client shelf(s): acme-corp
A skill on the shared shelf is visible to every member. Either publish it to that client's shelf
(--shelf <client>), remove the name, or re-run with --allow-client-names if the mention is intended.
```

The agent does not add `--allow-client-names`. It asks John which of the three he wants. He removes the sentence, the dry run passes, and the publish continues. Had the skill been meant for Acme Corp only, `--shelf acme-corp` would skip the guard because that shelf is the client's own.

## No signing key

Jane Doe has not set a signing key up yet, and the library publishes only commits signed with an SSH key from its allowed-signers list. The dry run works and its PRECHECK says `signing key: no signingKey is set in ...: --yes will refuse`. With `--yes`:

```
refused: no signingKey is set in ~/.config/agents-store/skillhub.json.
The skills library publishes only signed commits: ...
  1. create a key:  ssh-keygen -t ed25519 -f ~/.config/agents-store/skills-signing-key -C <label>
  2. put its path into ~/.config/agents-store/skillhub.json as "signingKey": ...
  3. give the public line that skillhub-setup.sh prints to the library administrator ...
Nothing was cloned, committed or pushed.
```

The agent does not create the key itself: it shows the three steps and lets Jane run `ssh-keygen`. If the commit is signed by another key than the configured one, the script says "the signature of the new commit does not verify", undoes the local commit and pushes nothing.

## Local changes

Someone edited `.claude/skills/release-notes/SKILL.md` inside `demo-project` by hand. Whatever the sync was about to do (update, move a pin, re-install a folder that came with `git clone`), it compares the files with the hashes in the marker, sees the edit and prints:

```
BLOCKED  library/release-notes: local changes — publish them or re-run with --force
```

No CLI call is made. The agent offers two choices and waits: publish the edit first (`/skillhub-ops:publish .claude/skills/release-notes` - the checkout takes the edited folder as the new version), or replace it with the library version using `--force`. It never picks `--force` itself.

## Secret-looking files and someone else's newer change

The publish refuses a folder that holds `.env` (not `.env.example`), `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `*.p12`, `node_modules/` or `.DS_Store`, and names the files; `--allow-files` is for the rare case where they are meant to be published.

When Jane Doe committed a new version of `release-notes` yesterday and Alex's source folder was installed last week, the PRECHECK says "you are replacing someone's newer change" with her commit, and `--yes` is refused until Alex either installs the library version again and merges, or passes `--overwrite-newer` on purpose. Git keeps her commit in the history, but it does not stop the overwrite.

## An own skill with the same name

`demo-project` has its own `.claude/skills/deploy/` (no `.skillhub/metadata.json`) and the list now contains `library/deploy`.

```
CONFLICT library/deploy: .../.claude/skills/deploy has no .skillhub/metadata.json: it is this project's own skill, never touched
```

The script exits 1 and leaves the folder alone. The user renames the own skill (or removes the entry) and re-runs. The same happens when two entries would install into one folder (`library/deploy` and `acme-corp/deploy`): the list is refused before anything runs.

## A rejected push

Two people publish at the same time. The second push is rejected, the script runs `git pull --rebase` once and pushes again. If both changed the same file it aborts the rebase, prints `The rebase was aborted`, names the one `git -C <checkout> reset --hard origin/main` command for the cache checkout, and exits 1. The source folder is never modified. A later publish also refuses a checkout that is still ahead of origin, so a failed push is never reused silently.
