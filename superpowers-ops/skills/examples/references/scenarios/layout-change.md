# Scenario: a layout change in three tasks

Project `demo-shop`. Request: «Move the price under the product title on the product card, make the card grid
two columns on phones, and align the badge.»

1. **Mode, said not asked:** «No TDD: layout. Testing: no TDD.» The plan header carries `Testing: no TDD`; each task
   ends with a verification command (the project's build, a screenshot of the page) and its expected output.
2. **Size:** 3 tasks, nothing risky, so the work runs inline with `superpowers:executing-plans`, no subagents.
3. **While working:** after each task only the tests that read the card component run, for example
   `npm test -- ProductCard`. Not the whole suite.
4. **Review:** one review of the whole branch at the end, as `superpowers-ops:code-reviewer`. The reviewer reads the
   diff and the reported test output; it does not re-run the suites.
5. **End of the work:** the full test run once, then the pull request.
6. **A finding of grade High:** the agent reads the fix's diff and its test output itself. No re-review: only a
   Critical finding earns one.
