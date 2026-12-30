# A prompt appeared

Goal: understand why the guard asked and answer it without approving blindly.

1. Read the reason in the prompt. It names the guard (`guard-bash.sh`, `guard-mcp.sh`, `guard-files.sh`), what it saw and the command or tool call.
2. Tell the user in plain words: which command it is, what it changes (which system, production or a test, dry run or for real), why the task needs it now, and what happens on a no.
3. Decide:
   - the command is what the task needs: the user approves once;
   - the command was reworded to slip past the guard: do not do that, ask for the real step instead;
   - the prompt is on everyday work (a false alarm): approve once, then report the command, so the guard gets a fix and a test.
4. No prompt, but the call came back with `agent-guard-ops refused the form of this command`: nobody was asked and nothing ran. Write the command as the reason says (a literal number, repository or database name; a process number instead of a pattern) and run it again. The clearer command may still ask, and then it is a real question.
5. A reason that says the check "failed twice" or "could not be analyzed" is a broken guard, not a danger of the command. The exit code is logged in `~/.claude/guard-errors.log` (never the command). Approve once if the command is fine and report the log line.
