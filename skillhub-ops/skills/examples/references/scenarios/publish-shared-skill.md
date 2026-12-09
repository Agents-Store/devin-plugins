# Scenario: publish a skill to the shared shelf

Alex Example wrote `release-notes` inside `demo-project` (`.claude/skills/release-notes/`) and wants the whole team to have it.

1. Dry run:

   ```
   /skillhub-ops:publish .claude/skills/release-notes
   ```

   Output (shortened):

   ```
   TARGET
     skill: release-notes
     shelf: library
     checkout: ~/skills-repo (main at 3f2a9c1)
   PRECHECK
     SKILL.md has name and description; no symlinks; no secret-looking files
     shelf 'library' is listed in shelves.json
     client-name guard: no client shelf is named in the skill text
     last commit on skills/library/release-notes: no commit touches it yet (a new skill)
     signing key: ~/.config/agents-store/skills-signing-key (SHA256:...): the commit will be SSH-signed and the signature verified against this key before the push
   CHANGE
     skills/library/release-notes: 2 files changed, 41 insertions(+)
     A   skills/library/release-notes/SKILL.md
     A   skills/library/release-notes/references/format.md
     signature: SSH, key SHA256:...
   ROLLBACK
     a dry run changes nothing; after --yes the exact revert line with the commit hash is printed here
   dry run: nothing was committed or pushed (the checkout itself was cloned or pulled locally).
   ```

2. The agent shows the plan and asks. Alex says yes; the agent re-runs the same command with `--yes`.

3. The script copies the folder (without `.skillhub/metadata.json` and `.git`), commits `feat(skills): library/release-notes` signed with Alex's key, checks that the signature verifies against that key, pushes `HEAD:main`, and prints:

   ```
   published: library/release-notes in commit 9be41d07c2aa (signed, key SHA256:...)
   The registry gets the new version from the server within a few minutes.
   ```

4. A few minutes later the agent checks with `agents-store skill search release-notes`. The skill is visible to shelf members; an anonymous visitor would get 403.

After the push the script prints the real rollback line:

   ```
   ROLLBACK
     git -C ~/skills-repo -c gpg.format=ssh -c user.signingkey=~/.config/agents-store/skills-signing-key revert -S --no-edit 9be41d07c2aa && git -C ~/skills-repo push origin HEAD:main
   ```

If Alex changes his mind, that line reverts the commit; the server then publishes the reverted content as a newer version. The version that already reached the registry stays there: it is removed only with `agents-store skill remove library/release-notes --remote`.
