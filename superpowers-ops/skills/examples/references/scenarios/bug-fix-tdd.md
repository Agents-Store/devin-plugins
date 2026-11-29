# Scenario: a bug fix in discount logic

Project `demo-shop`. Request: «A 100% coupon gives a negative order total. Fix it.»

1. **Mode:** «TDD: a bug fix in business logic.» No question to the user.
2. **Red first:** a test `total is zero when the coupon covers the whole order` in the cart suite. Run only that
   file; it fails with `-5` instead of `0`. That failure is the proof the test can fail.
3. **Green:** clamp the total at zero in `calculateTotal`. Run the cart suite and the suites of what calls
   `calculateTotal` (found by `grep`): the checkout suite. Not the whole project.
4. **Size and risk:** one task. A total that goes to a payment is money, so the review is not skipped: one review of the
   branch, as `superpowers-ops:code-reviewer`.
5. **End:** the full run once, before the push. One failure appears in an unrelated reporting suite; it also fails on
   the plain base branch, so the report names it and it does not block.
