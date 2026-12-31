---
name: examples
description: This skill should be used when the user asks "why did the guard ask me", "what does agent-guard-ops protect", "set up the guard for my server", "add my domain or production folder to the guard", "the guard asks about my own API", "how do I approve or change a guard", or wants an end-to-end walkthrough of the guard hooks and their options.
---

# agent-guard-ops Scenario Walkthroughs

The plugin has three `PreToolUse` hooks (Bash, MCP tools, file tools) and four options. Each scenario lists the exact steps and the check at the end. Pick the closest one and adapt the names.

| Scenario | When | File |
|---|---|---|
| First install on a machine | the plugin was just enabled and the options are still empty | [references/scenarios/first-install.md](references/scenarios/first-install.md) |
| A prompt appeared | the guard asked and the reason has to be read, answered or fixed | [references/scenarios/read-a-prompt.md](references/scenarios/read-a-prompt.md) |
| A new domain, API host or production folder | a key to a service of yours asks, or a production folder is not protected | [references/scenarios/extend-the-options.md](references/scenarios/extend-the-options.md) |
| Changing the guard itself | the guard's files or a merge in the marketplace repository asked | [references/scenarios/change-the-guard.md](references/scenarios/change-the-guard.md) |

Conventions in all scenarios:

- Names are placeholders: `example.com`, `deploy.example.org`, `/srv/<app>`.
- About a risky operation the guard asks, and the user can always approve; say in plain words what a command does before the prompt reaches the user.
- A refusal (`agent-guard-ops refused the form of this command`, or a request for four short lines) is for the agent: write the command or the explanation the way the reason says and run it again. Do not ask the user about it, and do not move the same command into a script.
- A false alarm (a prompt on everyday work) is a bug of the guard, not a reason to approve blindly: report it, with the command that asked.
