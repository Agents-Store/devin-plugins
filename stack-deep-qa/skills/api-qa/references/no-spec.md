# No spec: an OpenAPI draft from a HAR

When the app has no OpenAPI file and serves none, the web exploration already recorded what the API looks like. The browser
fixture of [web-qa](../../web-qa/SKILL.md) saves `network.har` for each test (`recordHar` with `content: 'omit'`, so no bodies)
under the spec project's `test-results/`. Never save a HAR with bodies for this purpose: they hold test-account data and
tokens, and a HAR never leaves `.deep-qa/`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" har2openapi --run "$RUN" --har "$HAR" --prefix "$BASE" --keep '^/api/'
```

`--har` names a file inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`).
The command runs `mitmproxy2swagger` 0.15.0 in two passes and touches no network. The first pass lists every path it saw as an
`ignore:` line under `x-path-templates`; `--keep` is a regular expression, and each path it matches is turned into a real
template before the second pass writes the draft (`runs/<run>/api/openapi-from-har.yml`; the default keeps every path). It never
passes `-e/--examples` or `-hd/--headers`, which would copy bodies and headers into the spec.

The draft is a starting point, not a contract:

1. Read it. Replace guessed path parameters by their real names (`{orderId}`), because `--operation` and the candidates use the
   template as written.
2. Add `security` and the response schemas that the HAR could not show; a draft with no declared responses gives Schemathesis
   little to compare with, and `ignored_auth` needs the declared auth scheme.
3. Save the edited file in the project (a spec under `.deep-qa/` is fine) and pass it to `--spec`.
4. Say in the report that the spec was derived from traffic: an operation the browser never called is not tested.

## From a mobile app

An Android app has no browser to record, and the traffic that matters is the app's own. `traffic_cmd.py` (the [mobile-qa](../../mobile-qa/SKILL.md) skill) captures it from the run's
emulator through a proxy that lets only the scope's backends and third-party origins through, keeps a HAR with no body and no credential, and draws the same draft from it:

```bash
python3 skills/mobile-qa/scripts/traffic_cmd.py ca-install --run "$RUN"
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --flow flows/login.yaml
python3 skills/mobile-qa/scripts/traffic_cmd.py openapi --run "$RUN"
```

`openapi` runs `har2openapi` on `runs/<run>/api/device.har` with the backend that the capture saw most as the prefix and imports the operations into the app model, so steps 1 to 4
above apply to the draft in the same way. An app that pins its certificates cannot be captured: the note says `pinned` and there is no draft.
[traffic.md](../../mobile-qa/references/traffic.md) has the rules and what is still unverified.

## From the app model

The static importers (a headless CMS collection rule, the Next.js routes, Noir) and the dynamic ones (`traffic_cmd.py openapi`, `import-har`) already put the app's operations into the
[app model](../../deep-qa/references/app-model.md). `export-openapi` writes them out as an OpenAPI skeleton, so that the role matrix and Schemathesis take them as a spec:

```bash
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/app_model.py" --root "$ROOT" export-openapi --run "$RUN" --secure-all --public '^/api/health$'
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" build --run "$RUN" --spec ".deep-qa/runs/$RUN/api/openapi-from-model.json"
```

The skeleton is paths and methods, marked as a draft (`x-deep-qa-draft`). It has no response schema, no request body and no example, and it never will: nothing in the model knows them. It supports:

- **The role matrix.** Authorization is the value of the draft: who may read, change or delete whose object. A matrix built from it works as it does from a real spec, with one difference that the report must state: **the security
  requirement is the tester's claim.** Without `--secure-all` no operation declares one and the matrix finds no leak (every route is "public"); with it every operation declares `bearerAuth` except the `--public` routes, and a cell
  that serves a role the object is not its own is reported as a leak. The leak is real, but that the route should have refused is the tester's statement, not the app's. A catch-all route (`[...slug]`, `{slug*}`) is drafted as
  a single path segment `{slug}`, so the matrix tests only one-segment paths for it: a deeper path under the same route is not tried.
- **Hurl flows.** Anonymous and per-role flows that the tester writes for the routes the skeleton lists; they need no spec.
- **A short Schemathesis run.** With no schema to generate from it sends empty inputs, so it can only find crashes (a 5xx), never a response that does not match a contract; the skeleton declares no 5xx, so every 5xx is a candidate.
  Run it short, and call it that.

**The label travels.** The skeleton carries `x-deep-qa-draft: true`, and every command that reads it says so: `api_cmd.py schemathesis` writes `"spec_kind": "drafted"` into the run's `invocation.json` and prints
`"spec": "drafted"` in its line (even when the run recorded no answer); `api_results.py candidates` prints it, writes `"spec": "drafted"` in `candidates/api-schemathesis.json`, and gives **every** candidate of the run an evidence file that
says `spec: drafted` and "responses are not checked: no schemas" (a bug as well as a security candidate), so the finding keeps it; `replay` prints it; `role_matrix.py build` records `spec_kind` and `spec_security` in `matrix.json` and
`build`, `show`, `run` and `check` print `spec`, `spec_security` and notes; its candidates, their invocation, `candidates/api-matrix.json` and their evidence carry both, and the evidence adds `security_note`: the security requirement was declared by the tester, not read from the app. Only a JSON skeleton is recognised (a YAML copy is not). `api_cmd.py cats` on a drafted skeleton exits 4 with "CATS needs
response schemas: a drafted skeleton has none"; Schemathesis runs and is labelled.

On a draft every 5xx is a candidate: the skeleton declares `default` only, so `declared_5xx` is 0 and the 501 a real spec lists is not excused. A write cell is sent with no body (the draft has no `requestBody`, so the matrix rows say `body: false`
and the hint "give a body with `--body`" is never given): a 400 or 422 answered to it is `inconclusive`, "the target refused the request before deciding access ... check the route by hand", never a denial and never a leak. The owner's own cell
that gets one says "the role may not perform this operation, or the id is wrong". Give a body with `--body` where the write matters.

It does not support CATS, which needs response schemas, a conformance check (`status_code_conformance`, `response_schema_conformance`), a body-aware write test (a write cell is sent with no body unless `--body` names one) or `--secure-all` as evidence
about the app. A matrix built from a draft that declares no security (`x-deep-qa-security: none`) says so in its build summary: every cell expects the actor to be served, so no leak can be found. A route the importers cannot see (a custom endpoint registered at run time) is not in the draft, and **an operation never seen is not tested**: say so in the report.

The honest wording for the report: "Spec: drafted from the app model (N operations, S static and D dynamic; no response schemas). Security was declared by the tester (bearerAuth on K operations), not read from the app. The role matrix tested authorization
only. Schemathesis ran a short crash hunt with empty inputs; responses were not checked. CATS: not run (no spec). An operation the importers never saw is not tested."

When there is no HAR either, write Hurl flows for the operations the human names, or ask for the spec: a fuzzer without a
contract only finds crashes.
