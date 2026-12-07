---
name: cli-recipes
description: This skill should be used when the user asks about "Infisical run", "infisical secrets", "inject secrets into a process", "Infisical export to .env", "infisical CLI commands", "manage secrets from the terminal", "Infisical folders", or "Infisical dynamic secrets lease" — the everyday Infisical CLI workflows for fetching, setting, injecting, and exporting secrets.
---

# Infisical CLI Recipes

Everyday command-line workflows. Assumes the CLI is installed, authenticated, and the project is linked (see the `setup` skill). Without a flag, environment variable or project-config setting, commands use environment `dev` and folder `/`.

## Command names (CLI 0.45)

Secrets Management commands live under `infisical secrets-manager` (alias `infisical sm`); the examples below use that form, which needs CLI >= 0.45.2. The older top-level `infisical run`, `infisical secrets`, `infisical export` and `infisical dynamic-secrets` are hidden from `--help` but keep working, so existing scripts need no change, and they are the form to use on an older binary. Two differences matter when moving a script:

- `secrets set` (create or update) has no equivalent under `secrets-manager`: use `secrets create` or `secrets update`, or keep the legacy `infisical secrets set` when you need both in one call.
- Deletes under `secrets-manager` ask for confirmation; without a terminal, pass `--yes` (`-y`). The legacy top-level deletes do not ask.

## Link a project (`init`)

```bash
infisical init                              # pick organization and project; writes .infisical.yaml
infisical init --project-id <project-id>    # no prompts
```

`.infisical.yaml` is the project config file (CLI >= 0.43.145). A legacy `.infisical.json` (`workspaceId`, `defaultEnvironment`, `gitBranchToEnvironmentMapping`, `defaultSecretPath`, `domain`) is still read and needs no conversion; when one directory has both, the YAML file wins. Do not re-run `init` just to convert: the new file holds only the project ID.

```yaml
version: 1
general:
  domain: https://eu.infisical.com      # optional: EU Cloud, dedicated or self-hosted
secrets-management:
  project-id: <project-id>
  environment: dev                      # optional default environment
  secret-path: /backend                 # optional default folder
  overrides:
    git-branch:
      - branch: main
        environment: prod
```

The `environment`, `secret-path` and `overrides.git-branch` keys need CLI >= 0.44.8. Unknown keys are ignored without an error, and a file named `.infisical.yml` is not read.

- Environment: `--env` > `INFISICAL_ENVIRONMENT` > git-branch override (only the part of the branch name after the last `/` is matched) > default environment > `dev`.
- Folder: `--path` > `INFISICAL_SECRET_PATH` > `secret-path` > `/`.

## Inject secrets into a process (`run`)

`run` is the core command — it fetches secrets and injects them as environment variables into the child process. No `.env` file ever touches disk.

```bash
infisical secrets-manager run -- npm run dev                        # inject into a command
infisical secrets-manager run --env=staging -- npm start            # pick environment
infisical secrets-manager run --env=prod --path=/api -- node app.js # scope to a folder
infisical secrets-manager run --path=/common --path=/web -- npm run dev   # merge folders (the last --path wins on conflict)
infisical secrets-manager run --recursive -- npm run dev            # also inject every sub-folder of the path
infisical secrets-manager run --tags=backend,critical -- npm run dev      # filter by tag slugs
infisical secrets-manager run --watch -- npm run dev                # restart on secret change (dev only)
infisical secrets-manager run --watch --watch-interval=30 -- npm run dev  # poll every 30 s (default 10, minimum 5)
infisical secrets-manager run --command "npm run migrate && npm start"    # chained shell commands
```

Useful `run` flags: `--expand` (resolve `${VAR}` references in secret values, default on), `--include-imports` (default on), `--secret-overriding` (personal secrets win over shared, default on), `--recursive` (sub-folders), `--watch-interval` (seconds between `--watch` checks), `--projectId` (or `INFISICAL_PROJECT_ID`; required under machine-identity auth, which does not read the project from the config file), `--project-config-dir` (point at the directory of the project config file in a monorepo).

## Read & write secrets (`secrets`)

```bash
# List
infisical secrets-manager secrets get                         # all secrets in dev:/
infisical secrets-manager secrets get --env=prod --path=/api  # scope by env + folder
infisical secrets-manager secrets get --env=staging --path=/ --recursive   # include every sub-folder
infisical secrets-manager secrets get --output=json           # json | yaml | dotenv instead of the table (script-friendly)

# Get
infisical secrets-manager secrets get DATABASE_URL
infisical secrets-manager secrets get DATABASE_URL PORT       # multiple at once
API_KEY=$(infisical secrets-manager secrets get API_KEY --plain --silent)   # capture into a var
infisical secrets-manager secrets get API_KEY --output=json   # structured alternative to --plain

# Create (fails, writing nothing, if a name already exists)
infisical secrets-manager secrets create STRIPE_KEY=sk_live_xxx DOMAIN=example.com
infisical secrets-manager secrets create TLS_KEY=@cert.pem    # load value from a file
infisical secrets-manager secrets create DB_PASS=secret --type=personal   # personal override (default: shared)
infisical secrets-manager secrets create API_KEY=abc --tag backend --tag production   # attach tags (repeatable)
infisical secrets-manager secrets create --file=./.env        # bulk import a .env / YAML file

# Update (fails, writing nothing, if a name does not exist; --tag replaces the existing tags)
infisical secrets-manager secrets update API_KEY=new-value --show-values   # the result table masks values unless asked

# Create or update in one call: the legacy command (overwrites existing values)
infisical secrets set --file=./.env

# Delete (asks for confirmation; a script without a terminal needs --yes, so check the target first)
infisical secrets-manager secrets delete STRIPE_KEY DOMAIN --type=shared   # default --type is personal: without it only your personal override is deleted
infisical secrets-manager secrets delete API_KEY --env=prod --path=/api --type=shared
```

### Folders

The folder name is an argument (CLI >= 0.45.0); `--path` is the parent folder.

```bash
infisical secrets-manager folders get                    # list folders at /
infisical secrets-manager folders create api --path=/
infisical secrets-manager folders delete api --path=/ --projectId=<project-id>   # deletes everything inside; asks first
```

`folders delete` always needs `--projectId`, and `--yes` without a terminal.

### Seed a teammate's .env

`generate-example-env` produces a key-only template (reads `DEFAULT:<value>` hints from secret comments). It exists only as a legacy command, hidden from help:

```bash
infisical secrets generate-example-env > .example-env
```

## Export secrets to a file (`secrets export`)

```bash
infisical secrets-manager secrets export > .env                       # dotenv to stdout
infisical secrets-manager secrets export --format=dotenv-export --output-file=./.env
eval "$(infisical secrets-manager secrets export --format=dotenv-eval)"   # load into the current shell (values are quoted)
infisical secrets-manager secrets export --format=json --output-file=./secrets.json
infisical secrets-manager secrets export --format=yaml --output-file=./secrets.yaml
infisical secrets-manager secrets export --format=csv  --output-file=./secrets.csv
infisical secrets-manager secrets export --env=prod --path=/api --tags=database
infisical secrets-manager secrets export --expand=false               # leave ${VAR} references literal
```

Formats: `dotenv` (default), `dotenv-export`, `dotenv-eval`, `json`, `yaml`, `csv`. `dotenv` and `dotenv-export` do not escape quotes inside values; `dotenv-eval` quotes every value, so it is the one to load into a shell with `eval` or `source` (no format escapes secret *names*, so only do that when every name is a valid shell variable name). `--output-file` takes a file or a directory — in a directory the CLI writes `.env`, `secrets.json`, `secrets.csv` or `secrets.yaml` depending on `--format`.

For custom output, pass a Go template and omit `--format`. Templates use the Infisical Agent's template functions, such as `listSecrets "<projectId>" "<env>" "<path>"` and `getSecretByName "<projectId>" "<env>" "<path>" "<name>"`, and choose their own project, environment and folder, so every other `export` flag except `--token` is ignored:

```bash
infisical secrets-manager secrets export --template=./secrets.tmpl
```

```text
{{- with listSecrets "<project-id>" "dev" "/" }}
{{- range . }}
{{ .Key }}={{ .Value }}
{{- end }}
{{- end }}
```

> Prefer `infisical secrets-manager run` over `export` for running apps — exporting writes plaintext secrets to disk. Export only when a tool genuinely needs a file.

## Dynamic secrets & leases (`dynamic-secrets`)

Generate short-lived, on-demand credentials (DB users, SSH keys) and manage their leases:

```bash
infisical secrets-manager dynamic-secrets --env=dev --path=/         # list dynamic secrets
infisical secrets-manager dynamic-secrets lease create db-postgres --ttl=1h --plain   # or --output=json|yaml|dotenv
infisical secrets-manager dynamic-secrets lease list db-postgres
infisical secrets-manager dynamic-secrets lease renew  <lease-id> --ttl=1h
infisical secrets-manager dynamic-secrets lease delete <lease-id>    # revoke; asks first, --yes for scripts
```

Write `--ttl` with a unit (`30m`, `1h`): the server reads a bare number as milliseconds.

## Scripting patterns

```bash
# Export a single secret into the current shell
export API_KEY=$(infisical secrets-manager secrets get API_KEY --plain --silent)

# Pipe all dev secrets as JSON into another tool
infisical secrets-manager secrets export --format=json | jq 'map(.key)'

# One-off command with prod secrets, no config file (machine identity)
infisical secrets-manager run --token="$INFISICAL_TOKEN" --projectId="$PROJECT_ID" --env=prod -- ./deploy.sh
```

## Useful global flags

| Flag | Description |
|------|-------------|
| `--env` (`-e` on `run` and `export`) | Environment slug (or `INFISICAL_ENVIRONMENT`; default `dev`) |
| `--path` | Folder path (or `INFISICAL_SECRET_PATH`; default `/`; repeatable in `run`, where the last one wins; `--recursive` includes sub-folders) |
| `--projectId` | Target project (or `INFISICAL_PROJECT_ID`; required with machine-identity auth) |
| `--token` | Machine-identity / service token (or `INFISICAL_TOKEN`) |
| `--domain` | Infisical instance URL for EU / dedicated / self-hosted (or `INFISICAL_DOMAIN`) |
| `--profile`, `--org` | Login profile / organization for this command only (or `INFISICAL_PROFILE` / `INFISICAL_ORG`) |
| `--output`, `-o` | `json`, `yaml` or `dotenv` output on `secrets`, `secrets get`, `dynamic-secrets` (preferred over `--plain`); on `secrets export` it is short for `--output-file` |
| `--plain` | Raw values only, no formatting; deprecated on the `secrets` listing, still valid on `secrets get`, `lease create` and `login` |
| `--silent` | Suppress update notices and tips |
