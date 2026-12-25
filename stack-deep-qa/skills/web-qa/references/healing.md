# Healing a spec

A spec can fail because the app changed under it: a button was renamed, a field moved, a page needs a moment more. That is
a `heal` item of `pw_results.py candidates` (a locator timeout outside an `expect`, or a strict-mode violation), with the spec
file and line. A failed `expect` is a bug candidate, not a heal item, even when its element was not found. Healing fixes the spec's way of finding things and nothing else.

## What `heal_check.py` accepts

It compares the spec before and after, token by token (comments are ignored), and accepts the change only when it is one
of these, anywhere outside an `expect(...)` expression:

- a different locator **at the action**: `page.getByRole('button', { name: 'Pay' }).click()` becomes
  `page.locator('#pay').click()`, `getByTestId('pay').first()` and so on (a chain that starts at an identifier and uses
  `.locator`, `.getBy*`, `.frameLocator`, `.nth`, `.first`, `.last`, `.filter`, `.and`, `.or`). A chain counts as a
  locator only where an interaction or a wait is called on it directly: `.click`, `.dblclick`, `.fill`, `.type`,
  `.pressSequentially`, `.press`, `.check`, `.uncheck`, `.setChecked`, `.selectOption`, `.setInputFiles`, `.hover`,
  `.tap`, `.focus`, `.blur`, `.clear`, `.dragTo`, `.scrollIntoViewIfNeeded`, `.waitFor`;
- an added or removed wait: `page.waitForTimeout(...)`, `page.waitForLoadState(...)`, `page.waitForSelector(...)`, and
  `<locator>.waitFor(...)`, as a statement of their own;
- a changed or added `timeout: <number>` (an options object left empty by it is dropped, so `.click({ timeout: 10000 })`
  equals `.click()`);
- a comment.

Everything else is refused. An `expect(...)` expression with its whole call chain must stay token for token the same: the
assertion, its locator, its matcher and its expected value, so `.not`, `expect.soft`, `test.skip`, a removed `expect` and a
changed expected value are all refused. The arguments of a locator call or of a wait must hold plain values: a banned word
(`expect`, `test`, `function`, `eval`, `new`, `require`, `import`, `await`, `delete`, `yield`, `async`, `class`), an arrow
function, an assignment, a call that is not a locator call, or a call of a call stops the chain from being treated as a
locator, so the change shows up as a difference and is refused. A spec that cannot be tokenized (an unterminated string, a
template, a comment, a regular expression, unbalanced parentheses) is refused too.

Every other locator chain stays token for token the same, so the locator an assertion could look at cannot be retargeted:
a locator kept in a variable (`const status = page.getByText('Paid')`), a locator passed to a helper that asserts on its
parameter, a returned locator, and a read whose result is asserted (`textContent`, `innerText`, `inputValue`,
`getAttribute`, `isVisible`, `count`, `all*`, `evaluate*`, ...). A heal of such a locator is refused and becomes a
candidate. A spec that binds `expect` to another name (`import { expect as e }`, `const { expect } = test`, `const e =
expect.configure(...)`, `const e = test.expect`, `expect` passed to a function) is refused outright, with a message naming
it, because the assertions can then no longer be told apart.

This is a token comparison, not a parser, and it errs toward refusing. It checks that the healed spec still asserts the
same things about the same locators; it does not prove that the spec is right.

## The procedure

1. Copy the failing spec away from `specs/`, into a `heal/` folder of the spec project that you create first (a file under
   `specs/` is scanned as a helper):

```bash
PROJECT="$ROOT/.deep-qa/runs/$RUN/web/project"
mkdir -p "$PROJECT/heal"
cp "$PROJECT/specs/$FLOW.spec.ts" "$PROJECT/heal/$FLOW.before.ts"
```

2. Look at the page with playwright-cli (snapshot, `generate-locator`) to find the new locator.
3. Edit the locator or the wait in `specs/<flow>.spec.ts`. Change nothing else.
4. Judge the edit:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/heal_check.py" --before "$PROJECT/heal/$FLOW.before.ts" --after "$PROJECT/specs/$FLOW.spec.ts"
```

   Exit 0: keep the edit and run the flow again (`pw_project.py test`). Exit 4: put the old spec back. The message names
   the first difference.
5. At most two heal rounds per flow. After that, or after any refusal, stop healing.

## A refused heal is a candidate, not an edit

When `heal_check.py` refuses, or the healed spec still fails the same way, do not edit the assertion or the expected value
to make it pass. Restore the original spec. Look at what the app does: if the page no longer offers what the flow needs
(the button is gone, the status text changed), that is a finding candidate for the verifier, with the screenshot of the failing
run as evidence. State plainly that the test is right and the app is wrong, or that the flow needs a human decision. A
spec that was healed stays in the run's `web/project/specs/` and is not copied into the user's project; regression tests go
into the project only on a separate branch and after the human agreed.
