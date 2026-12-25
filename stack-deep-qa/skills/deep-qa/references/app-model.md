# The app model and the flows

The app model is one graph of what the application under test offers: pages, forms and API operations. It lives in
`.deep-qa/app-model.json` (schema `deep-qa/app-model@1`). The web and API skills pick what to test from it, and
the explorer fills it in. The flows of one run live in `.deep-qa/runs/<run id>/flows.json` (schema
`deep-qa/flows@1`) and name nodes of the model.

## Nodes and edges

A node is keyed by its id and holds `kind`, `surface`, `path`, `source`, `roles`, `risk`, `seen` and `where`; an
operation also holds `method`, a form its `form` name.

| Field | Values |
|---|---|
| `kind` | `page`, `form`, `operation` |
| `surface` | one of the plugin's surfaces: `web` for pages and forms, `api` for operations, `android` for the screens of an Android app, `mcp` for the tools, resources and prompts of an MCP server |
| `source` | `static` (read from the source), `dynamic` (seen in traffic or while exploring), `both` |
| `roles` | the roles seen using the node, sorted |
| `risk` | any of `auth`, `payment`, `data`, `admin`, sorted |
| `seen` | the latest dynamic sighting, UTC, or null |
| `where` | the first place it was found (`file:line`), masked and cut to 300 characters, or null |

A node written by hand (`add --node` or `add --node-file`) holds the fields `kind, surface, path, method, form, source, roles, risk, seen, where` (`method` for an operation, `form` for a form) and no other. It has no `id`: the id is made from
the surface, the kind, the path and the method or form (see **Id grammar**), so a node with an `id` key is exit 2 with `a node has no id field: the id is made from surface, kind, path (and method or form)`.

An `android` page also holds what the Android importers state about it, and a later sighting replaces it (`exported`, `links`, `package` from a
manifest; `elements` from a screen; `fields` on its form): see **Android** below. An `mcp` operation holds `params` and, for a resource or a name that is not a plain identifier, `facts`: see **MCP** below. The model may also hold `android`, `{<package>:
{usesCleartextTraffic, debuggable}}`, the facts of an imported manifest (`true`, `false`, or null where it says nothing).

An edge is `{from, to, kind}` with kind `links`, `submits`, `calls`, `reads`, `writes` or `requires-role`. `from`
is always a node. `to` is a node for `links`, `submits` and `calls`, and a plain name (an entity, a role) for the
other three.

## Id grammar

| Node | Id | Example |
|---|---|---|
| page | `<surface>:<path>` | `web:/checkout` |
| form | `<surface>:<path>#<form>` | `web:/checkout#payment` |
| operation | `<surface>:<METHOD>:<path>` | `api:GET:/orders/{id}` |
| MCP tool, prompt, resource | `mcp:ANY:/tools/<name>`, `mcp:ANY:/prompts/<name>`, `mcp:ANY:/resources/<sha8>` | `mcp:ANY:/tools/echo` |

A path is normalised so that one route has one id: `:id`, `[id]` and `<id>` become `{id}`, a catch-all becomes
`{name*}`, a segment made only of digits, or a UUID, becomes `{id}`, and the query, a matrix parameter and a trailing
slash go. A segment that only starts with letters and ends with digits, such as `/p0`, stays as it is. Operations from
a framework that does not name the method have the method `ANY`.

Risk comes from the path, by keyword and case-insensitively: `login`, `auth`, `token`, `password`, `session`, `signup`,
`register`, `otp`, `2fa` give `auth`; `pay`, `checkout`, `order`, `invoice`, `billing`, `cart`, `subscription`,
`refund` give `payment`; `admin`, `manage`, `staff`, `internal` give `admin`; a POST, PUT, PATCH or DELETE gives
`data`. When two sightings meet, their roles and risks are united, the later `seen` wins, and the first `where` stays.

## Importers

Every importer reads at most 16 MiB of strict UTF-8 JSON, nested at most 64 levels, with at most 20000 entries
(exit 5 otherwise). An entry that lacks what it needs is skipped and counted. Each prints
`{"added": n, "updated": n, "skipped": n}`.

| Command | Reads | Tool |
|---|---|---|
| `import-noir FILE` | the JSON of `noir scan -f json` | Noir, in its pinned image |
| `import-openapi FILE` | an OpenAPI 3 document: `paths` times the eight methods | JSON directly; `.yml` and `.yaml` through the `yq` image |
| `import-pages DIR` | `app/` and `src/app/` (page and route files, route groups and slots dropped, intercepting and private folders skipped), `pages/` and `src/pages/` (`pages/api` is operations with method `ANY`; `_app`, `_document`, `_error`, `404`, `500` are skipped) | none, plain files; symlinks are not followed. A run that adds and updates nothing prints a warning on standard error that names the folder to use (the parent of an `app/` or `pages/` folder that was passed itself, or the sub-folders of a monorepo that hold one); exit stays 0 |
| `import-astgrep FILE [--src DIR]` | `ast-grep --json=stream` output of this plugin's three rules | ast-grep, in the `debian-slim` image |
| `import-android-manifest --file FILE [--package P]` | an `AndroidManifest.xml`: the activities and the facts, see **Android** | none, plain XML (no document type, at most 2 MiB) |
| `import-hierarchy --file FILE --screen NAME` | a `uiautomator dump`, as the page (and form) of one screen | none, plain XML; `device.py dump --screen NAME` does it in one step |
| `import-mcp-tools --file FILE` | the tools, resources, resource templates and prompts of `runs/<run>/mcp/inventory/*.json`, or of an Inspector list result: see **MCP** | none; JSON as above, masked on the parsed form |
| `import-har FILE --run RUN` | a HAR 1.2 file; only entries whose URL a target of `scope.yml` covers; HTML documents are pages, other requests operations, static assets are skipped | none |
| `add --node JSON` | one node, or `add --edge JSON` for one edge | none |
| `export-openapi --run RUN` | writes, and reads nothing: the model's `api` operations as a drafted OpenAPI skeleton: see **Exporting a drafted OpenAPI skeleton** | none |

`import-har` turns an HTML document GET (response type `text/html`) into a `web` page node, so that a page seen in
traffic merges with the same page found in the source; every other entry (any other method or response type) becomes an
`api` operation node. Both are source `dynamic`, with `seen` set to the entry's start time.

`import-har` needs a valid `scope.yml`: without one it imports nothing and exits 4. A third-party call is never
imported, and the match is the guard's own target matching, not a comparison of origins.

`import-pages` reads only the folders `app/`, `src/app/`, `pages/` and `src/pages/` of a Next.js project, and nothing else: on a server-rendered app, a React Router app or any other stack it finds no page and says so on standard error.
For such a stack write one node file per page or route (a file tool, one JSON object per file, no `id`) and run `add --node-file` for each file in a shell loop, then plan the flows over the nodes with `flows.py add`:

```bash
for f in ".deep-qa/runs/$RUN"/nodes/*.json; do
  python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . add --node-file "$f"
done
```

The ast-grep rules sit in `assets/ast-grep/` and are strict YAML. `payload-collection` finds a collection config with a
`slug` next to `fields`; the importer turns each slug into Payload's REST routes: GET and POST on `/api/<slug>`, and
GET, PATCH and DELETE on `/api/<slug>/{id}`. `directus-endpoint` finds `router.<method>(<path>, ...)` inside
`defineEndpoint(...)`; the mount point is the extension's own `id` when the file declares one, else its folder name,
and `where` records the file so a wrong guess is visible.

`react-navigation` finds the `name="..."` string of a `<X.Screen>` element (`Stack.Screen`, `Tab.Screen`, a bare `Screen`) in `.tsx` files; each name
that is a plain string literal beginning with a letter becomes the page `android:/<name>` (the screen's own name, not an activity class), source `static`. A name held in a variable or a template, a
`.jsx` file (the rule's language is `tsx`) and the file-based routes of Expo Router are not found. Run with the pinned ast-grep 0.51.3 (live run of 2026-12-12; `fixtures/astgrep/live/react-navigation.jsonl`): the four literal names (`Stack.Screen`, `Tab.Screen`, a bare `Screen`, a screen with children) are found, and a variable, a template, another element and a `.jsx` file are not.

## Android

An Android screen is a `page` node `android:/<class relative to the package>`, the way the manifest importer writes it (`com.example.shop.ui.Login` is `android:/ui.Login`), and a screen with an editable field also has the form
`android:/ui.Login#form`. Write a flow step's node, and the name of a dumped screen, the same way. Three sources fill them.

**The manifest** (`import-android-manifest`) reads whatever manifest the caller gives: the project's source `AndroidManifest.xml`, or a merged one from a
build. The source manifest lacks the entries that libraries contribute (an activity or a deep-link filter of a library is missing from it), so a merged
manifest gives the fuller picture. The file is read as plain XML, at most 2 MiB, nested at most 64 levels, and refused (exit 5) when it holds a `<!DOCTYPE` or
`<!ENTITY`; a link or a file that is not regular is exit 2. Every `activity` and `activity-alias` becomes `android:/<class>`, the class written relative to
the package (`.ui.Login` and `com.example.shop.ui.Login` are both `ui.Login`; a class of another package keeps its full name). The node holds
`exported` (the manifest's attribute; with no attribute, true for an activity with an intent filter and false for one without, as before Android 12),
`package` and `links`: the `{scheme, host}` pairs of its intent filters that accept the VIEW action and name a scheme (host null when the filter names none;
a placeholder instead of a scheme or host makes the filter unknown, and an unknown filter gives no link). `usesCleartextTraffic` and `debuggable` of the
`application` go under `android.<package>`. A source manifest of a Gradle project has no `package` attribute: pass `--package`, which may not contradict
a manifest that has one.

`maestro_cmd.py` reads these links: an `openLink` of a flow may use a custom scheme only when a deep-link filter of the scope's app declares it (and, where the
filter names a host, that host). Without an imported manifest of the scope's app a custom scheme is refused.

**The view hierarchy** (`import-hierarchy`, or `device.py dump --screen NAME`) keeps for each element only its `resource-id`, its `class` and the boolean
flags (`checkable`, `checked`, `clickable`, `enabled`, `focusable`, `focused`, `long-clickable`, `password`, `scrollable`, `selected`, those that are true).
`text` and `content-desc` are dropped everywhere: they can hold what a user typed, a role's values among them. The page lists at most 300 elements that have a
resource id; the form lists the editable fields (a class ending in `EditText`, or `AutoCompleteTextView`) with their id, class and `password`, and its risk
holds `auth` when one is a password field. The same screen seen again replaces the page's elements. `device.py dump --screen` deletes the dump it pulled after a successful import; a dump that is kept
(`evidence/android/ui-dump.xml`) holds the screen's texts with the scope's role and target secret values masked (on the decoded text of each attribute and text node, whatever
escaping the file uses; only values of six characters or more, the masker's own rule, so a shorter value is not masked). An identifier field of a role (`username`, `user`, `login`, `email`, `account`) is not a secret: its value stays visible unless its value is shaped like a credential.

**React Navigation** (the rule above) gives the screen names of a React Native app.

## MCP

`import-mcp-tools --file FILE` makes one `operation` node of surface `mcp` and method `ANY` for every item an MCP server listed, source `dynamic`:

- a tool: `mcp:ANY:/tools/<name>`; a prompt: `mcp:ANY:/prompts/<name>`. A name that is not a plain identifier (letters, digits, `_` and `-`, starting with a letter or `_`, at most 64) is
  written as eight hex digits of its hash, and the name is the node's `facts.name`, so that a hostile name cannot bend an id (`../x` or a digit-only name would read as a path or as `{id}`).
- a resource or a resource template: `mcp:ANY:/resources/<sha8>`, eight hex digits of the hash of the URI (or template). The URI itself is the node's `facts`: `{uri, kind: resource|template, mimeType?}`.
  When the first eight digits of the hash are all digits (`norm_path` reads those as `{id}`), the first window of eight that holds a letter is used.
- `params` is `[{name, type, required}]` from a tool's `inputSchema.properties` and `required`, or from a prompt's `arguments` (type null); no description, default or enum value is kept. A tool that
  declares `destructiveHint` gets the risk `data`; the path keywords add the rest.

The file is the server's: it is cleaned and masked on its parsed form (`importkit.mask_parsed`) before anything is read. The Inspector's `{result: {...}}` envelope is opened; any other shape is read as it
stands. A file that says `complete: false`, records `failures`, or holds none of `tools`, `resources`, `resourceTemplates`, `prompts` is **exit 5**: an incomplete or empty reply is not an empty server.
An item that is not an object or has no name or URI is skipped and counted. `mcp_probe.py` and the flows read these ids.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-mcp-tools --file ".deep-qa/runs/$RUN/mcp/inventory/tools.json"
```

## CLI trees

`import-cli-tree --file FILE` reads `runs/<run id>/cli/tree.json` (`cli_discover.py tree`, `references/discovery.md` of `cli-qa`): every command becomes the `operation` node `cli:ANY:/<command path>` (the root is `cli:ANY:/`),
its flags and positional arguments are its `params`, and `how` it was found (`static`, `probe`, `help`, `code`), whether the CLI hides it, its path words and its description are its `facts`. The file is the CLI's: it is
cleaned and masked on its parsed form first. A command name is a path part only when it is a plain word (`[A-Za-z0-9][A-Za-z0-9._:-]{0,63}` that the route normaliser leaves as it is); any other name, and a name made of
digits, is eight hex digits of its hash and the name is the fact `command`. A tree that is not complete and holds only a root with no flags, arguments or usage is **exit 5**: an unanswered question is not an empty CLI. An
incomplete tree that did say something imports, with a warning on stderr.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-cli-tree --file ".deep-qa/runs/$RUN/cli/tree.json"
```

## Exporting a drafted OpenAPI skeleton

`export-openapi --run RUN [--out FILE] [--secure-all] [--public REGEX]...` is the reverse of `import-openapi`: it writes the model's `api` operation nodes, static and dynamic, as an
OpenAPI 3.0.3 JSON document, so that `role_matrix.py build`, Schemathesis and Hurl flows can start on an app that ships no spec (see [no-spec](../../api-qa/references/no-spec.md)).
It reads the model and changes nothing in it, and sends nothing.

- **Where.** `runs/<run>/api/openapi-from-model.json`. `--out` takes a new name directly in `runs/<run>/api/` (or a file there that is an earlier draft, `x-deep-qa-draft: true`: a capture such as `device.har` is never replaced), or a file inside `candidates/` or `verify/` of the run, as the importers confine theirs; any other path (a state file, a symlink, a folder,
  `api/matrix/`) is exit 2.
- **What is in it.** Paths and methods, and nothing the model does not know. Every operation has `responses: {"default": {"description": "not described"}}` and no other key: **no response schema, no request body, no example and no operation id is ever
  invented.** A path variable is declared once on the path item as a required string (`:id`, `[id]`, `<id>` and `{id}` are one `{id}`; a catch-all `[...slug]` is `{slug}`; a name that repeats in one path gets `_2`).
  An operation with the method `ANY` (a framework that does not name it) is **skipped and counted**, never expanded into every method, and so is a model route that cannot be a path. A page, a form and the operations of the `mcp` and `cli` surfaces are not in it.
- **Security is the tester's claim, not the app's.** Without `--secure-all` no operation declares a security requirement (and the role matrix then expects every route to be served to everyone, so it can find no leak). With it, every operation declares `bearerAuth`
  except the paths a `--public` regular expression matches (`re.search`, repeatable, at most 20 of at most 200 characters; `--public` without `--secure-all` is exit 2). A bare pattern opens every method of the path it matches; a pattern that starts with an
  HTTP method and a space, `--public 'GET ^/api/health$'` (the method in any case), opens that method only, so a public GET leaves the POST of the same path secured. A route can also be marked public in the model: an `api` operation node whose `roles` hold `public`
  (`add --node` with `"roles": ["public"]`) is left without security like a `--public` one, and the output counts those in `public_marked` (not the ones `--public` names too) and says so in a note. Nothing else in the model says which routes need a credential: the draft says so in
  `x-deep-qa-security`, and a report that uses it says so too.
- **The label.** The document carries `x-deep-qa-draft: true`, `x-deep-qa-sources: {"static": n, "dynamic": m}` (an operation seen both ways counts in each) and `x-deep-qa-security` (`"declared by the tester"` or `"none"`). Every later result that used the draft says
  `spec: drafted` (`api_cmd.py`, `api_results.py` and `role_matrix.py` read the marker).
- **Output.** `{"out", "operations", "skipped", "static", "dynamic", "secured", "public", "public_marked", "security", "spec": "drafted", "notes"}`; `notes` also holds the notes of `runs/<run>/extract.json` (see **Extracting from the source**). Exit 4 when the model holds no `api` operation with an HTTP method ("no api operation in the model: run the importers first", and no file is written),
  exit 5 when a route holds the value of a role or target secret (nothing is written), exit 2 for a run that does not exist or a refused `--out`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . export-openapi --run "$RUN" --secure-all --public '^/api/health$'
```

## Extracting from the source

`extract` runs the three static steps on one source folder, in order, and writes a summary to
`runs/<run id>/extract.json` (the ast-grep step runs every rule of `assets/ast-grep/`, the React Navigation one included):

1. Noir: `noir scan /src -f json -o /out/noir.json` in its image, with `--network none`, the source mounted read-only
   and a private temporary folder for the output. Never a probe, export or AI flag.
2. The bundled ast-grep rules: the pinned platform binary mounted read-only into the `debian-slim` image, one run per
   rule, no network, source read-only.
3. `import-pages` on the folder.

Nothing is written into the source tree. A tool that is not installed skips its step with a line on stderr that names
it, and the command still exits 0; a tool that ran and failed makes the command exit 5 after the other steps ran.
Install a tool with `provision.py install --tool noir` only after the human agreed.

After the three steps `extract` reads the TypeScript and JavaScript files of the folder (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.mts`, `.cts`; no symlink, no `node_modules`; at most 5000 files, the first 1 MiB of each) for the text `endpoints:` followed by `[`, which is
how a CMS config declares custom routes. No importer reads that array. When at least one file has it, the result and `extract.json` get a top-level `notes` list with the line `N file(s) declare an endpoints array (custom routes of a CMS config) that no importer reads:
add them with add --node-file, and treat the OpenAPI draft as incomplete`, and the same line goes to standard error; `notes` is absent when nothing matches. `export-openapi` copies the `notes` of `runs/<run>/extract.json` into its own `notes`. A reader for the array
itself does not exist yet: the routes it declares reach the model only by `add --node-file`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-android-manifest --file ./app/src/main/AndroidManifest.xml --package com.example.shop
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-hierarchy --file ./ui-dump.xml --screen Login
```

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . extract --src ./src --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-openapi ./openapi.yaml
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-har ./network.har --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . show --json
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . validate
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . coverage --run "$RUN"
```

## Flows

A flow is `{id, surface, role, risk, class, title, steps: [{node, action, data}], status, result, spec}`. The `spec` of an `android` or `ios` flow is
its Maestro file, `mobile/flows/<name>.yaml` in the run folder, the name lower-case letters, digits, `.`, `_` and `-` (it is the name the JUnit report calls
the flow by); `flows.py` refuses (exit 2) any other spec for such a flow. The id
follows the flow-id pattern of the guard, `class` is one of the guard's action classes, `risk` holds any of the four
risks, and `status` is `planned`, `running`, `passed`, `failed`, `blocked` or `skipped`.

`flows.py add` refuses (exit 2) a flow whose id is taken, whose step names a node that is not in the model, or whose
`data` holds a credential value. A `${VAR}` reference passes, a literal next to it does not. `list` orders by the
highest risk first (`auth`, `payment`, `data`, `admin`), a flow without risk last, then by id.

A flow, like a node, is passed as a file (`--file`; `app_model.py add` takes `--node-file` and `--edge-file`): write the JSON with a
file tool, so no text of a page is ever part of a command line. The file holds:

```json
{"id": "checkout-guest", "surface": "web", "role": "guest", "risk": ["payment"], "class": "mutate", "title": "Guest pays", "steps": [{"node": "web:/checkout", "action": "open", "data": null}]}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . add --run "$RUN" --file "$FLOW_FILE"
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . list --run "$RUN" --status planned --json
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . set --run "$RUN" --flow checkout-guest --status passed --result "paid" --spec specs/checkout-guest.spec.ts
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . show --run "$RUN" --flow checkout-guest
```

`coverage --run` lists the nodes that no flow step refers to, highest risk first: the explorer's to-do list. Its output carries a `note` that says what it counts: covered means a flow step names the node; a page a spec only visits is not counted: add a step for it.
Counting the pages that specs visited is not done: a spec that visits many pages still shows few of them covered until a flow step names each.

## The order the explorer fills the model in

1. `extract` on the source folder, when there is one: the static skeleton, cheap and read-only.
2. `import-openapi` for every specification the project ships.
3. Exploration of the running application: each page, form and call it sees goes in with `add --node` (source
   `dynamic`, the role it was seen as), links and submissions with `add --edge`. A browser capture goes in with
   `import-har`.
4. `coverage --run` after the flows are planned; the uncovered nodes with a risk come first.

Every write holds a lock and replaces the file atomically, so agents can fill the model in parallel.
