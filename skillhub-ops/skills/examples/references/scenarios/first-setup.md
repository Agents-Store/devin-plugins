# Scenario: first setup on a new machine

Jane Doe joins Acme Corp and wants the team's skill library in her projects.

1. The agent loads the `skillhub-library` skill and runs the dry run:

   ```
   /skillhub-ops:setup --registry https://skills.example.com --skills-repo git@example.com:acme/skills.git --checkout ~/skills-repo
   ```

   The plan shows `TARGET` (config path, registry, repository, checkout), `PRECHECK` (`node: v22.x`, `npm: 10.x`, `agents-store CLI: missing`), `CHANGE` (install the CLI with `npm install -g agents-store@^0.2.0`, write the config), an `IMPACT` that says the CLI install is global and the registry is contacted only after `--yes`, and a one-line `ROLLBACK` (`rm -- <config>` for a first setup). Nothing was written and no registry was contacted.

2. Jane agrees. The agent re-runs with `--yes`. The CLI is installed, the config is written, and only then `agents-store whoami --registry https://skills.example.com` runs. It fails: no key is stored yet. The agent does not suggest `agents-store login` (its device flow can hang in 0.2.0 without a token).

3. The script prints how to store the key. The agent does **not** ask Jane for it:

   > Open https://skills.example.com/dashboard/tokens, create a key, then run `agents-store auth set <key> --registry https://skills.example.com` in your own terminal and tell me when it is done.

4. Jane stores the key. The agent runs `/skillhub-ops:status`; `whoami` prints `Jane Doe <jane@example.com>` and the skill list part says there is no `.agents-store-skills.json` yet, with the hint to use `/skillhub-ops:add`.

Result: the machine is ready; no key was ever typed into the chat or a file.
