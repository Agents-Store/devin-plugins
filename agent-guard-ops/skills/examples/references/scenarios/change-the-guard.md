# Changing the guard itself

Goal: a fix of a hook lands in the plugin repository without the guard being switched off on the way.

1. The guard asks before any write under a folder named `agent-guard-ops`: a copy of the Agents Store repository, the plugin cache, a path written through the GitHub MCP. Say which hook you change and why before the prompt.
2. Change the hook in a working copy of the repository on a branch, and put the case first into the suite of that hook (`tests/guard-bash.test.sh` and the two others). Add its twin too: the everyday command next to it that must stay silent. Put the label and the command in single quotes: bash runs a command substitution in double quotes while it reads the line. Run a suite only with `bash tests/in-container.sh <suite>`; never change the stop in `common.sh` to run it directly.
3. Prove the new check with a mutant: add a line to `tests/mutants.sh` that switches the check off in a copy of the hook, and run `ONLY='<part of its name>' bash tests/in-container.sh mutants.sh`. It must say `caught`.
4. Run `scripts/plugin_test.py --plugin agent-guard-ops`, `scripts/scrub-check.sh --strict plugins/agent-guard-ops` and `python3 scripts/safety_check.py --base origin/main plugins/agent-guard-ops`.
5. Open a pull request. Merging it asks (every merge in the marketplace repository does, because the network is needed to tell whether the pull request touches the guard): the user decides on the merge, not the agent.
