# Role matrix

The role x operation x foreign-object replay (spec section 8.3) covers what Schemathesis' BOLA check cannot: writes and cases with
several roles. `role_matrix.py` builds the matrix, records who owns what, sends the cells and re-checks what leaked. It never invents a request
body: a write cell is sent without one, unless `--body` names a file for its operation (see "Bodies").

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" build --run "$RUN" --spec .deep-qa/openapi.yaml
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" build --run "$RUN" --spec .deep-qa/openapi.yaml --privileged admin
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" own --run "$RUN" --role alice --operation 'GET /orders/{id}' --id 1001
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" own --run "$RUN" --role bob --operation 'GET /orders/{id}' --id 1002
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" show --run "$RUN" --cells
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" run --run "$RUN" --base "$BASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" run --run "$RUN" --base "$BASE" --writes
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" run --run "$RUN" --base "$BASE" --writes --body "PUT /notes/{id}=.deep-qa/runs/$RUN/bodies/note.json"
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" check --run "$RUN" --base "$BASE" --cell "$CELL"
```

## Steps

1. `build` reads the OpenAPI document (JSON, or YAML through the pinned yq reader, so a YAML spec needs the `yq` image) and the
   roles of `scope.yml`. The spec must lie inside the project (exit 2 otherwise). Run it again after the spec or the scope's roles
   change: it keeps the owners that still fit and reports `dropped_owners`. `--privileged ROLE` (repeatable) names a role that is
   legitimately served other roles' objects, such as an admin or a support role; see below. Without the flag a rebuild keeps the
   earlier list, `--no-privileged` clears it.
2. `own` records, once per role and object, which object that role owns: the object the operation addresses and its id. The id comes
   from the sandbox seed or from an object a flow created (read it from the flow's own response, never guess). Recording the same
   role and object again replaces the id and clears that owner's `stale` flag (see "Stale owners" below). Do this for at least two roles: with one role the only foreign actor is `anonymous`, so a run covers no role against another role. Anonymous is always a foreign actor, because it owns nothing.
3. `show` prints the roles, operations, owners (each with its `stale` flag, and `stale_owners` counts them) and counts, and `coverage` (see below); `--cells` adds every cell.
4. `run` sends the cells. `check` sends one cell's actor and owner again.

A spec drafted from the app model works here (`build --spec .deep-qa/runs/$RUN/api/openapi-from-model.json`) and every output then says `spec: drafted`: `build`, `show`, `run` and `check` print `spec`, `spec_security` and, for `build` and `run`,
`spec_notes` (`notes` for `run`), and `results.json`, the matrix candidates and their evidence carry it (`spec`, `spec_security`). `spec_security` is read from the parsed operations, never from the file's own `x-deep-qa-security` text: `declared by the tester` when at least one operation requires a credential, `none` when none does. A matrix candidate also carries `spec_security` (in its invocation and in `candidates/api-matrix.json`) and its evidence file says `security_note`: "the security requirement was declared by the tester, not read from the app", so a finding read from the candidate alone does not look like the app ignoring its own auth. The security of such a spec is the tester's claim, not the app's (`--secure-all` at export): a leak it finds is real, that the route should have refused is the
tester's statement, and the report says so. A draft that declares none (`spec_security: none`) expects every cell to be served, so the matrix finds no leak; export again with `--secure-all` and build again.

**A spec that covers part of the app.** When the project has an app model, `build` compares the spec's operations (the rows with an
object parameter and the collection routes it leaves out) with the model's `api` routes. A spec with fewer than half as many operations
as the model has routes gets a warning on standard error and a `warnings` entry in the printed document, naming both counts: a route
that is not in the spec has no cell, so the matrix says nothing about it. The usual cause is a live OpenAPI document that lists only
the documented part of the API; build from a fuller spec. There is no warning without an app model (or with one that cannot be read),
when the model holds no api route, or for a spec drafted from the model itself.

## Coverage: what a green matrix does not cover

`show` and `run` print `coverage`: how many operations have cells, how many do not and why, with the first 50 listed. An operation
has no cell when its path holds several parameters (one id fills one parameter: `multi_parameter` counts them) or when no owner is
recorded for its object yet (`own` it). Routes with no parameter are not rows at all: `build` counts them as `collections_left_out`.
A run with no leak says nothing about any of these, and with fewer than two roles in `scope.yml` no foreign role is tested at all
(`run` prints that in `notes`). Say it in the report.

`run` also prints `cells`: `in_matrix` (every cell of the matrix), `selected` (the cells this run was asked for), `ran` (the cells that
have a judgement in `results.json`, from this run or an earlier one: `ok`, `leak` or `inconclusive`) and `not_run`. When `ran` is less
than `in_matrix`, or an operation has no cell, `notes` says "the matrix is incomplete: N of M cells ran" and why the others did not.
Every cell the run was asked for and did not send has a `skipped` row with its reason, so `counts.skipped` is the number of cells that did
not run: a write cell without `--writes`, a cell of a role with no token, a cell the run stopped before reaching, a group with a stale
owner. A cell no run has selected yet has no row; `notes` counts those too ("not selected in any run so far").

## Running the cells (`run`)

`run --base URL [--cell M-...]... [--writes]` sends one guarded Hurl run per cell through `api_cmd.py hurl`'s own code (the same
route, the role token in a private file, the scrub, the guard's rate limits and approvals): class `observe` for GET, HEAD and
OPTIONS, `mutate` for a write. The Hurl file is the operation's method and path with the owner's id, an `Authorization: <scheme>
{{token}}` line (the scheme word of the actor's login recipe, Bearer by default) unless the actor is `anonymous`, `HTTP *` and a capture of the status. An anonymous cell has no Authorization line,
no `--role` and no secrets file.

**Roles that log in.** The word before `{{token}}` is `Bearer`, or the scheme of the actor's login recipe (`api_cmd.py login --scheme JWT`). A role's token comes from the
environment, or when that has none from the run's own store (`runs/<run>/secrets/role-tokens.env`, written by `api_cmd.py login`): log in once per role first, then build and run
the matrix, and log in again after `sandbox.py reset` of the whole sandbox or when a token has expired. When every answer the run got was `401` and at least one came from a role,
`notes` says "every cell answered 401: tokens may be stale: run `api_cmd.py login --all`".

- **Roles with no token.** A role needs a token to be an actor or an owner. A role whose session is a cookie has none, and neither has a
  role nobody logged in. When `--actors` is not given, `run` leaves such a role out instead of stopping: its cells as actor and every
  cell on an object it owns are not sent, each is a `skipped` row that names the role, `notes` says "roles with no token left out of this
  run: A, B (a cookie-session role has none): their cells were not sent", and `coverage.roles_left_out` lists them. When no cell is left
  the run ends with exit 2. A role named in `--actors` that has no token still ends the run with exit 2: you asked for it by name.

**What a role can be.** A role is an `Authorization: <Bearer, JWT or Token> <token>` header, here as in every tool; an API-key header or a cookie session cannot be a role (the word list is closed on purpose, the masker must recognise it). On a leased machine the role's values come from the machine's `secrets.env`, loaded only by `exec --with-secrets`; without it `role_matrix.py run` exits 2 with "the environment variable ... is not set".

- **Writes.** A write cell runs only with `--writes` and only when `--base` is a published port of the run's own sandbox; each is
  followed by `sandbox.py reset`, and a reset that fails ends the run with exit 4. On staging or production only read cells run
  (the output's `writes` says so) and every write cell is `skipped`.
- **Order.** Read groups first. In a read group (one operation on one owner's object) the owner's own cell goes first; a foreign
  cell is judged against what the owner just got. A **write group** runs the other way round, because a write changes the object:
  each foreign cell is preceded by a read of the same object by its owner (the **existence check**: the group's GET cell, the
  operation on the same path first, else the one on the object's own path, else any GET by id) and followed by the reset, and the
  owner's own write cell runs **last**. For two foreign actors the requests are: read, foreign write, reset, read, foreign write,
  reset, owner write, reset. `--cell` sends the named cells and the owner cell of each.
- **Judging.** `leak`: `expect` is `deny`, the owner got a 2xx and so did the actor. For a write the owner's proof is the existence
  check; the owner's own write, sent afterwards, is not needed for the verdict. `inconclusive`: the owner's own request did not
  succeed (the role may not perform the operation, or the id is wrong), a denied cell was answered with a 5xx (a server error is
  no denial; the reason carries the status), or an operation without a security requirement answered an actor with a non-2xx;
  never a candidate. For a **foreign write**, `inconclusive` also means that the object was gone before the request: its
  existence check did not return 2xx (the reason says "the object was gone before the request" and names the missing object),
  and the write is not sent. A 404 or 410 from the actor is a denial (`ok`) only when the existence check passed immediately
  before. An object with no read operation has no existence check: its foreign write is `leak` on a 2xx and `ok` on another
  refusal, but stays `inconclusive` on a 404 or 410, never `ok`, because the object may never have been there. **HTTP 429** is the
  target's rate limit, no access decision: a cell whose actor, owner or existence read was answered 429 is `inconclusive` with the
  reason "the target rate-limited the request: run again alone or later; this is not a denial", for a read, a foreign write and an
  owner's own cell alike, and that reason comes before every other (the role "may not perform it", the owner "did not succeed", the
  object "was gone"). So a 429 is never `ok` and never a leak; run the cell again alone, with `--cell`, or later. `ok`: the answer is
  what `expect` says. `failed`: no response. `blocked`: the guard refused an earlier cell of the class (the first guard code ends the
  exit code). `skipped`: a write cell that may not run.
- **Bodies.** `--body OPERATION_ID=FILE` (repeatable, one per operation, on `run` and `check`) sends a JSON body with every cell of
  that write operation, the owner's and the foreign ones. The operation id is the one `show` lists (`PUT /notes/{id}`). The file is
  a JSON object or array of at most 64 KiB inside the run folder (`.deep-qa/runs/<run>/`) or directly in the project's `.deep-qa/inputs/`
  folder, where `remote.py put` leaves a file (a link that leads out of both folders does not count),
  and holds only demo or sandbox data. It is written as one compact line after `Content-Type: application/json` and goes through
  the Hurl gate like any request: a bearer value, a token or the value of a role secret in it is refused with exit 4 before anything
  is sent, and the message never repeats it. A body for a read operation, a file outside the run folder and `.deep-qa/inputs/`, or one that is not JSON is
  exit 2. A write cell sent **without** a body that was rejected as invalid (400 or 422) is `inconclusive` and says so: for the
  owner's cell "the owner's own request was rejected as invalid: give a body with `--body`", and for a foreign write the same,
  because validation may run before the access check, so that answer is no denial. The "give a body" hint is for an operation the
  document gives a request body (the matrix row's `body`) only: a foreign DELETE the document gives no body, answered 400 or 422 with
  no body, is still `inconclusive` (the same reason as any write: validation may run before the access check) but says "the target refused the
  request before deciding access (HTTP 422); this is not a denial: check the route by hand" and never "give a body". A candidate that was found with a body is checked
  with the same `--body`: the replay command of a candidate does not carry it, so add it to the `check` command.
- **Stale owners.** A reset runs after every write cell, and a reset may take away the object whose id was recorded (an
  auto-numbered id is not given again). So after a reset every owner is marked `stale: true` in `matrix.json`, and a group whose
  owner is stale is **not sent**: its rows are `skipped` with the reason "owner ids are stale after a reset: record them again
  with `own`". Inside one write group the existence check before each foreign write decides whether the object is still there.
  Between groups run `own` again for the owners of the next group (an `own` clears only that owner's flag); a rerun that sent nothing
  keeps the earlier row. So a full `run --writes` sends the first write group only: run the others with `--cell` after `own`.
  `check` is never refused for a stale owner: its own existence check says whether the object is there.
  The `run` summary says how much was left out: `stale_groups_skipped` counts the groups (an operation on one owner's object) that were not sent, and a line in `notes` prints the exact
  command for each owner's object (`role_matrix.py own --run RUN --role ROLE --operation 'OPERATION' --id <ID>`, the id being the one the sandbox holds now; at most five, then how many more).
- **Candidates.** `candidates/api-matrix.json`, `API-` ids built as the other importers build them, oracle `bola` (a read), `bfla` (a
  write, CWE-285) or `ignored-auth` (anonymous). Evidence under `evidence/api/role-matrix/`: the owner's and the actor's status and a
  masked excerpt of at most 2000 characters of each response (for a write, the "owner" is the existence read). Without `--body` a
  write cell on an operation that needs a body is `inconclusive` (400 or 422) or `ok` (another 4xx), never a candidate: the matrix does not
  prove writes safe.
- **Files.** `results.json` (schema `deep-qa/role-matrix-results@1`: one row per cell with `outcome`, `status`, `owner_status`,
  `reason` and the Hurl run `folder`, plus `counts`). Every run merges into the earlier files: a cell's row and candidate are
  replaced only by a real judgement (`ok`, `leak`, `inconclusive`). A rerun that sent nothing (`skipped`: no `--writes`, off the
  sandbox), was refused (`blocked`), got no response (`failed`) or was rate-limited by the target (an `inconclusive` with the
  "rate-limited" reason, from the actor, the owner or the existence read) keeps the earlier row and candidate and adds `last_attempt` to the
  row. That holds for every earlier row, a `leak` and an `ok` as well as one that judged nothing: a rate-limited rerun over an earlier
  `skipped`, `blocked` or other `inconclusive` row keeps that row as it was (the cell still counts under the earlier outcome, for example
  as `skipped`) and records the rate-limited answer only in `last_attempt`. That is intended: a refusal by a rate limit says nothing about
  access, so it never replaces what an earlier run found or left unjudged. A run that ends early (a failed reset, an error, Ctrl-C) still writes the rows it judged and an `error` note.
- **Ledger.** Every run writes a note `{"scanner": "role-matrix", "status", "exit", "results", "seconds"}` (`results` is the number of
  candidates), with `error` when it did not run to its end; the guard's codes give the same outcomes as the scanners.

**How long a run takes.** Each cell is one guarded Hurl run (a tool container start): about five seconds measured on a leased host, so cells = operations x actors, times five seconds, is the floor; a write cell adds a `sandbox.py reset` (see "Stale owners"), which takes longer. Split a long run with `--reads-only`, `--actors A,B` and `--cell M-ID` (each run merges into the results of the earlier ones), and start it as a background job on a lease (`exec --timeout` bounds it).

## Re-checking (`check`)

`check --base URL --cell M-...` sends the actor's cell and the owner's again and prints `{"reproduced": bool, "completed": bool,
"actor_status", "owner_status", ...}`. For a read cell `reproduced` is true when the actor was served again (2xx) and the owner
still is. For a write cell the owner's read of the object (the existence check) comes first, then the actor's write, then the
owner's own write: `reproduced` is true when the actor was served (2xx) right after a passed existence check, and the owner's
later answer is evidence only (`existence_status`, `existence_checked` and `owner_status` are printed). So when the owner's own
write is refused by the guard or does not run after the actor was served, `reproduced` stays true and `completed` stays true,
the exit code stays 0 and `owner_note` says why that step did not run (a refusal of the actor's own request still ends the
check with the guard's code). `--body` reaches the actor's and the owner's writes, never the existence read. When the existence read
is not 2xx, nothing is sent to the object: `reproduced` is false, `completed` is false and `reason` starts with "object
missing" (record the owner ids again with `own`; that is not a non-reproduction). An object with no read operation has no
existence check (`existence_checked` is false). `completed` is false when a request got no response or the guard did not run it:
that is not an attempt. **A 429 is no attempt either**: when the existence read, the actor's request or (for a read cell) the owner's
request is answered 429, `reproduced` is false, `completed` is false and `reason` is "the target rate-limited the request: run again
alone or later; this is not a denial", never "object missing"; a write check's owner step is evidence only, so a 429 there changes
nothing. A write cell needs
`--writes` and the run's own sandbox (exit 4 otherwise) and is followed by a reset after each request. The owner's own cell and a
cell that expects `allow` are refused (exit 2), and so is a cell whose candidate recorded another request than the matrix derives
now (`own` recorded the owner's id again): run the cell again with `run --cell`, then check it. Every path after the first request
prints one JSON object and writes a ledger note, and a write that was sent is always followed by a reset attempt. A matrix candidate's `api_results.py replay` is this command.

## What is in `runs/<run>/api/matrix/matrix.json`

Schema `deep-qa/role-matrix@2`. Every key below is required and no other key is allowed. A `deep-qa/role-matrix@1` file (its owners
have no `stale` flag) still loads, with every owner not stale, and is written back as `@2` by the next `build` or `own`. A plugin that
only knows `@1` refuses a `@2` file with exit 5: copy the plugin version with the matrix when a lease runs the matrix.

| Key | Content |
|---|---|
| `schema` | `deep-qa/role-matrix@2` |
| `spec_kind`, `spec_security` | optional, both or neither: `"drafted"` and `"declared by the tester"` or `"none"`, only for a matrix built from a skeleton that `app_model.py export-openapi` drafted (see [no-spec](no-spec.md)); a `build` from any other spec drops them |
| `operations` | `{id, method, path, params, secured, body}` per operation whose path holds a `{param}`; `id` is `METHOD /path/{param}`; `body` is optional (see below) |
| `roles` | the roles of `scope.yml` in order, then `anonymous` |
| `privileged` | the roles that are legitimately served other roles' objects: scope roles, never `anonymous`, each once |
| `owners` | `{object, id, role, stale}`: the object (the path up to its parameter, parameters written `{}`, so `/orders/{id}/invoice` is the object `/orders/{}`), its id, the role that owns it and whether a reset ran since the id was recorded |
| `cells` | `{id, operation, actor, object, owner, expect}`: one actor against one operation on one owned object |

- `body` is true when the document gives the operation a `requestBody` (or an OpenAPI 2 `body` or `formData` parameter). Only then does
  a 400 or 422 on a write that was sent with no body say "give a body with `--body`"; a DELETE the document gives no body is never
  told to. The key is optional so that a matrix written before it still loads: such a row is guessed from the method (POST, PUT and
  PATCH take a body, DELETE does not) until the next `build` records it.
- `secured` is the operation's own `security` when it has one, else the document's. An empty list, or a list with an empty
  requirement `{}`, means public. A `security` value that is not a list of objects ends `build` with exit 5.
- `expect` is `allow` when the actor owns the object, is privileged or the operation is not secured, otherwise `deny`. A public
  operation therefore expects success for everyone, anonymous included: it is never "ignored authentication". A privileged role's
  foreign cells expect `allow`, so an admin that reads or changes other roles' objects is not a leak, while every other role and
  anonymous still expect `deny`. Name the privileged roles when you build: without it every admin cell is a `leak` and its
  candidate replays "reproduce" trivially. The list is validated on read like the rest, and the cells stay derived from it.
  **Privilege is per role, not per operation.** A role that is privileged for reads is expected to be served every operation on
  other roles' objects, writes included, so its write cells expect `allow` and a write that it should not be allowed (a support role
  that may read orders but not delete them) is not reported as `bfla`. Name a role privileged only when it may do all of it, and say in the report
  that the privileged roles' write access was not tested.
- A cell id is `M-` and 8 hex digits of the sha256 of `operation|actor|object|owner`: it does not change when an owner's id changes.
- Only an operation with exactly one path parameter has cells (one id fills one parameter). An operation with several is a row
  that never has a cell; `build` counts them as `multi_parameter_rows_without_cells`, and `own` refuses them with exit 2.
- Collection routes (no parameter) are left out and counted as `collections_left_out`.

## Refusals and bounds

| Input | Result |
|---|---|
| a spec outside the project, a missing file, an operation not in the matrix, a role not in the scope, `anonymous` as an owner | exit 2 |
| no matrix yet (`own`, `show` before `build`) | exit 2, the message names `build` |
| an owner id with `/`, `..`, `%`, white space, a control character, a character outside letters, digits and `._~@:+=,-`, over 128 characters, or the value of a role or target secret | exit 2 |
| a role named `anonymous`, a repeated role name or more than 31 roles in `scope.yml` | exit 2 |
| a matrix with another version, a missing or extra key, a wrong type, a link, over 32 MiB, or cells that are not what the other keys derive | exit 5 |
| a spec that is not JSON or YAML text, has no `paths`, or has more than 2000 operations with an object parameter | exit 5 |
| a matrix that would hold the value of a role secret, or more than 500 owners or 40000 cells | exit 5 for a secret in the spec, exit 2 for the counts |
| the yq image is not installed | exit 4 |
| `run` or `check` with a base that is not an http(s) origin, a role without a token that `--actors` names (without `--actors` the role is left out) or when no cell is left, an unknown cell, a matrix with no cells; `check` of the owner's own cell or of a cell that expects `allow` | exit 2 |
| a `--body` that is not `OPERATION_ID=FILE` for an operation of the matrix, names a read operation or an operation twice, is outside the run folder and `.deep-qa/inputs/`, over 64 KiB or not a JSON object or array | exit 2 |
| a failed sandbox reset, a missing Hurl image, a refused Hurl file or a `--body` that holds a literal credential; `check` of a write cell without `--writes` or off the run's sandbox | exit 4 |
| the guard did not run a cell (124 timeout, 125 refused, 126, 127) | results are written; the first such code is the exit code |
| a cell's tool exited with 124 to 127 itself (`docker run` exits 125 on an engine error; the guard reports it as 123) | that cell is `failed` ("the target gave no response"); no class is blocked and the next cell is tried |

An owner id is object data, not a secret. It still goes through the project's value scrub, and so does every text the command prints.
