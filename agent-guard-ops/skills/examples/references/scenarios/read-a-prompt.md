# A prompt appeared

Goal: understand why the guard asked and answer it without approving blindly.

1. The call comes back first, with what the guard saw and a request for four short lines. Nobody was asked and nothing ran. Look at the finding: if the task does not need this step, leave it out and stop here; do not do the same thing another way.
2. Explain it in plain words, in the language the user writes in: what will be done, with that risk in it; where (which system, production or a test); why the task needs it now; whether it can be undone, and how. For a Bash command this is the `description` of the call, for an MCP or file tool the `description` of the command `echo agent-guard-<id>` that the refusal names. Then make the same call again: now it asks.
3. Decide:
   - the command is what the task needs: the user approves once;
   - the command was reworded to slip past the guard: do not do that, ask for the real step instead;
   - the prompt is on everyday work (a false alarm): approve once, then report the command, so the guard gets a fix and a test.
4. No prompt, but the call came back with `agent-guard-ops refused the form of this command`: nobody was asked and nothing ran. Write the command as the reason says (a literal number, repository or database name; a process number instead of a pattern) and run it again. The clearer command may still ask, and then it is a real question.
5. A reason that says the check "failed twice" or "could not be analyzed" is a broken guard, not a danger of the command. The exit code is logged in `~/.claude/guard-errors.log` (never the command). Approve once if the command is fine and report the log line.
