# Oracles: what becomes a candidate

`pw_results.py candidates` reads the JSON reports of the attempts of one flow. Everything below is oracle level 1:
a rule decided by code, with no model judgement. A level 2 oracle needs a second look by the verifier, and a level 3
oracle (a model's reading of text or layout) may only report an observation.

| Oracle | Comes from | Kind | Severity |
|---|---|---|---|
| `assertion` | a failed `expect` in the spec | bug | high |
| `pageerror` | `deep-qa-oracles`: an uncaught exception in the page | bug | medium |
| `http-5xx` | `deep-qa-oracles`: a 5xx response from the scope's own origins | bug | high |
| `request-failed` | `deep-qa-oracles`: a request that failed for a reason other than the policy | bug | low |
| `axe` | `deep-qa-axe`: a WCAG violation found by axe | bug | critical to high, serious to medium, moderate to low, minor to info |

An attachment of the failed or passed test carries `deep-qa-oracles` (`{"oracles": [...], "blocked": [...]}`) and, after
`checkA11y`, `deep-qa-axe` (`{"url": "/path", "violations": [...]}`). A test that calls `checkA11y` on several pages attaches one
`deep-qa-axe` for each, and every attachment of both names is read (their entries together are capped at 1000 a test; an
attachment that is not valid JSON is skipped and the others still count). An accessibility candidate is one per rule and page:
its `route` is the page's path (no query, id segments written `{id}`) and `actual` starts `on <path>`; a report written by an
older fixture has no `url`, and the route is then the test title as before. Oracles of a passing test are candidates too: a page error that
the spec did not assert on is still a bug. A candidate has every finding text field plus `oracle_level`, `reproductions`,
`flow`, `evidence` and `env`, and it passes `findings.normalize`, so it can be stored as it is.

## Reproductions and signatures

A candidate is one per (oracle, route, signature). Its `reproductions` is `{"passed": n, "attempts": m}`: the number of
reports in which the signature appears and the number of reports read (a report that was skipped is no attempt). A bug is
confirmed when it appears in at least 2 attempts out of 3; below that it stays unconfirmed, and confidence is `low`.

The signature is the first line of the message, plus the `Expected:` and `Received:` lines for an assertion. An `expect(x, 'message')` keeps its message as the first line and puts the matcher line (`expect(locator).toHaveText(expected) failed`) next to it, so the signature holds both and two messages are two candidates. ANSI codes go;
times, numbers, hex ids and UUIDs become `N`, URLs become their path with `{id}` segments, quoted values stay; the result
is cut to 200 characters and masked. So the same failure in two runs has the same signature, and a different expected
value has a different one. `route` is the page path found in the error, else the spec's title.

The title is not the signature: an `assertion` candidate's title is the first line of the message with only the masking pass and URLs cut to their path, so the numbers of the message stay (`DOMPurify 3.0.0 predates the 3.1.0 nesting fix`) while the signature, the identity, writes them `N.N`. Another version number in the same message is the same candidate. The titles of the other oracles keep the signature's form.

## What does not become a candidate

- **Heal items.** A locator timeout outside an `expect` (`locator.click: Timeout ... waiting for getByRole(...)`) and a
  strict-mode violation (a locator that matched several elements, anywhere) say that the spec cannot find its element.
  They go to `heal` with the spec file and line from `errorLocation`. A failed `expect` is never a heal item, even when
  its element was not found (`element(s) not found`): that is an `assertion` candidate, because the healer must keep
  every `expect` as it is. The verifier dismisses it when the locator inside the `expect` was simply stale.
- **An aborted request.** A `request-failed` entry with `error` `net::ERR_ABORTED` is the browser cancelling its own request: a page load cut because the spec went on to another page, a prefetch, a `fetch` that the next navigation or a redirect cancelled, an image cut off. It is never a candidate, whatever the fixture's `navigation` mark says. The entries are counted: the written file and the summary `pw_results.py candidates` prints carry `"noise": {"request-aborted": N}` (the key is there only when N is above 0). A request that fails any other way (`net::ERR_CONNECTION_REFUSED`, `net::ERR_CONNECTION_RESET`, `net::ERR_FAILED`, a DNS error) still is a candidate.
- **A designed refusal.** A server may answer 5xx on purpose (a 503 for a feature that is switched off). The flow's writer says so with `pw_results.py candidates --expect-status "POST /api/checkout 503"` (repeatable; the method and the path as the 5xx candidate shows them, id segments written `{id}` or as they are; the status is a 5xx). A matching `http-5xx` entry is not a candidate; the count goes into the written file and the summary as `"expected": N` (only when above 0). The expectation belongs to the flow's writer, not to the verifier: record it in the flow's `--result` (`flows.py set --result "expects POST /api/checkout 503"`), so that the report shows why the entry is missing. A malformed value is usage (exit 2).
- **Blocked requests.** `blocked` lists `{origin, method}` for what the policy stopped (`WEBSOCKET` for a socket). A page
  that calls a third party the scope does not list is not a bug of the app; tell the human, who may list the origin.
- **`other`.** A test timeout without a locator, a navigation timeout, `axe canary failed`, a refused API call. The first
  line is kept so that nothing fails silently; decide by hand.
- **Skipped reports.** A report over 32 MiB, not UTF-8 JSON, nested deeper than 64 levels, with more than 5000 tests, or not
  a Playwright report is counted in `skipped` and read no further.

## Evidence

Attachments with a `path` are copied only when they are screenshots (`.png`, `.jpg`, `.jpeg`); a trace or a video holds the typed passwords
and the request headers, so the spec project records neither (`trace` and `video` are `off` in `assets/playwright.config.ts`) and no other
file type is ever copied. A screenshot is copied to `evidence/web/<flow>/<id>/` of the run when the file is
a regular file inside `web/project/`, reached without a symlink, and at most 100 MiB. Any other path (outside the project,
a symlink, too big) is not read and is counted in `refused_paths`; a nonzero count means a report named a file it should
not have, which is worth a look. Candidates list the copies as `evidence/web/...` paths, up to 12 per candidate. A security
finding needs evidence; a web bug is stronger with the screenshot.

A screenshot that holds the value of a role or target secret in its bytes (a metadata chunk, say) is not copied, and all copies of a
run together may take at most 200 MiB (`MAX_EVIDENCE_BYTES`); a file that is not copied for either reason is counted in `skipped`.
What a screenshot shows on screen cannot be scrubbed by value: do not type a real password into a flow that is screenshotted.

Everything that goes into a candidate passes `secrets_scrub.scrub` (`masking.mask_text` plus the value of every role and target secret of six characters or more: a shorter value is never hidden by value, `masking.MIN_SECRET_LEN`, README "The value scrub matches exact strings"),
and a secret in an error message appears as `***`. After each attempt `pw_project.py test` scrubs the attempt's own files in place the
same way (the JSON report, also inside its base64 attachment bodies, and the HAR the fixture records); a binary file that holds a
value, or a file over 64 MiB, is removed; so is a JSON report whose base64 attachment bodies could not be scrubbed (not JSON, too big,
rewrite failed). A removal is a ledger note and is listed under `removed` in the attempt's entry of the command's output.
