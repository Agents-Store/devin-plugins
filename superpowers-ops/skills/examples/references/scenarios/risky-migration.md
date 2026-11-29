# Scenario: a risky change, a database migration

Project `demo-shop`. Request: «Split `customers.name` into `first_name` and `last_name`, with a data migration.»

1. **Size and risk:** 5 tasks, below the 8-task line, but a migration over personal data is risky, and risk wins over
   size. The work goes through `superpowers:subagent-driven-development`: a review of every task and of the whole
   branch at the end.
2. **Mode:** `Testing: TDD` in the plan header: migrations are on the TDD list.
3. **Models:** the implementers run on `sonnet` from the detailed plan; every review runs as
   `superpowers-ops:code-reviewer` on `opus`. No `model` is passed in the Agent calls.
4. **Briefs:** each names its task's suites, says «no full run», and carries the `Testing:` line.
5. **Task 3 review:** a Critical finding, the migration drops rows whose name has no space. The fix is made, and
   this one earns a re-review (at most one per task). The re-review is clean.
6. **Task 5 review:** a Medium finding. The agent reads the fix's diff and its test output; no re-review.
7. **Final review of the branch:** clean. The whole test run happens once, then the pull request.
8. **If the re-review had still shown a Critical finding:** the agent fixes it itself in the main session with a test
   that reproduces it; if that still fails, it stops and asks the user.
