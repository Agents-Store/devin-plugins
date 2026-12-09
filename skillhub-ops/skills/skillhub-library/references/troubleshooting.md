# Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `whoami` fails or says unauthorized | no key stored, wrong registry, or the key was revoked | issue a key at `<registry>/dashboard/tokens`, run `agents-store auth set <key> --registry <registry>`, check `registry` in the config. Do not use `agents-store login`: in 0.2.0 its device flow hangs when no token is stored |
| publish: "refused: no signingKey ...", "signingKey points to ... which does not exist", "is not an absolute path" or "cannot read the git version" | the library publishes only signed commits and no usable SSH signing key is configured | run `ssh-keygen -t ed25519 -f <path> -C <label>`, put the path into the config as `signingKey` (`skillhub-setup.sh --signing-key <path> --yes`), give the line `skillhub-setup.sh` prints to the library administrator |
| publish: "the signature of the new commit does not verify" | git signed with another key than the configured one (for example ssh-agent offered a different key), or the key cannot sign | the local commit was undone and nothing was pushed; point `signingKey` at the key the library knows, or at its `.pub` file when ssh-agent holds it |
| the commit is on the library's `main` but never reaches the registry | the key is not in the library's allowed-signers list yet | give the administrator the line printed by `skillhub-setup.sh` |
| publish exits 3 | the skill text names a client shelf and the target is the shared shelf | publish to that client's shelf (`--shelf`), remove the name, or pass `--allow-client-names` if the mention is intended |
| publish: "shelf ... is not in shelves.json" | typo, or the shelf was never created | add it to `shelves.json` in the skills repository first (a normal commit) |
| publish: "the rebase was aborted" or "push failed again" | someone changed the same skill since your checkout, or the remote is unreachable | run the printed `git -C <checkout> reset --hard origin/main`, re-run the publish; the source folder is untouched |
| publish: "ahead of origin/main" | an earlier publish committed but never pushed | run the printed reset line; nothing of yours is lost, the skill folder is the source |
| publish: "origin differs from the configured skillsRepo" | the config was changed after the checkout was made | point `checkout` at a new folder (or fix `skillsRepo`) and re-run |
| publish: "replacing someone's newer change" | the folder was committed after your copy was installed; git keeps the old state but does not stop the overwrite | install the library version again, merge your edits, or pass `--overwrite-newer` on purpose |
| publish: "look like secrets" | `.env`, a key, `node_modules` or similar in the skill folder | remove them; `--allow-files` only if they are meant to be published |
| publish: "checkout has uncommitted changes" | the cache clone was edited by hand | discard or commit those edits in the checkout, re-run |
| published, but the registry shows the old version | the server timer has not run yet | wait a few minutes, then `agents-store skill search <name>` |
| sync: "local changes — publish them or re-run with --force" | the installed copy was edited in place; the files no longer match the hashes of its marker | publish the edit, or re-run with `--force` to replace it |
| sync: "re-installed: not in this machine's inventory" | the skill came with `git clone`; `skill update` only knows skills installed on this machine | nothing to do: unchanged folders are re-installed with `add --force`, edited ones are blocked |
| sync: "preview: skipped, it needs a key" | the dry run found no key for the registry in use (neither the environment variables nor the stored login) | `agents-store auth set <key> --registry <registry>`, or run with `--no-preview` if the plan alone is enough |
| sync: "preview unavailable" | the download of that skill failed (network, the key lacks the shelf, the version does not exist) | the plan is unaffected; fix the cause (see `whoami`) and re-run the dry run before `--yes` |
| sync: "same skill folder" | two entries (other shelf, same name) would install into one folder | keep one entry |
| sync: CONFLICT on a skill | a folder with that name exists without the marker (the project's own skill), or from another shelf | rename the own skill or the entry; the sync never overwrites it |
| sync: "refused entry" | the list has an entry that is not `<shelf>/<skill>[@version]` | fix the line; nothing was changed |
| a pinned project does not get the new version | pinned on purpose | `/skillhub-ops:add <shelf>/<skill>@<new-version>` |
