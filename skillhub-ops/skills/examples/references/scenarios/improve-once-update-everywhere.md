# Scenario: improve once, updated everywhere

`library/release-notes` is used by `demo-project` (follows the latest) and `demo-shop` (pinned to `1.0.0` while the team tests changes).

1. Alex fixes a typo in the skill and publishes it again (`/skillhub-ops:publish ...`, then `--yes`). The commit is `feat(skills): library/release-notes`; the registry gets version `1.1.0` within a few minutes.

2. In `demo-project` the list file is:

   ```json
   { "skills": ["library/release-notes"] }
   ```

   `/skillhub-ops:status` says `installed 1.0.0, update check: 1.1.0 available`. The agent runs the dry run of `/skillhub-ops:sync`:

   ```
   CHANGE
     update: library/release-notes - installed 1.0.0, follows latest
       agents-store skill update library/release-notes --agent claude-code --dir <project>/.claude/skills
       version: 1.0.0 -> 1.1.0 (would be installed)
       files: 0 added, 0 removed, 1 changed
         changed: SKILL.md
       diff of the changed and added text files:
         --- a/SKILL.md
         +++ b/SKILL.md
         @@ -8,3 +8,3 @@
         -Write the changelog in pasts tense.
         +Write the changelog in past tense.
   ```

   Because a key is available, the dry run downloaded the new version into a private temporary folder (not into the project, and without touching the machine's CLI inventory) and shows what it changes. The agent shows the user this diff and asks: a skill is instructions the agent will follow, so the user reads what changes before saying yes. Without a key the plan says `preview: skipped, it needs a key` and shows only the actions.

   After the user's yes and `--yes`, the skill is at `1.1.0` and the run prints the same summary and diff of what was installed.

3. In `demo-shop` the list is `["library/release-notes@1.0.0"]`. The sync plan says `keep: already at pinned 1.0.0` and calls nothing. When the team is ready:

   ```
   /skillhub-ops:add library/release-notes@1.1.0 --dir demo-shop
   ```

   The entry is replaced (not duplicated), the list stays sorted, and the sync runs for only this entry. The installed folder is unchanged (its files still match the hashes in its marker), so the call is `skill add library/release-notes --scope project --agent claude-code --version 1.1.0 --force`; `--force` is needed because `skill add` refuses an existing folder, and it is safe only because nothing was edited. If someone had edited the folder, the sync would say "local changes — publish them or re-run with --force" and call nothing.

4. Commit the changed `.agents-store-skills.json` and `.claude/skills/release-notes/` in each project.
