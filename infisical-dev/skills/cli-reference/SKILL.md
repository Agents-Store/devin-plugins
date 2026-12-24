---
name: cli-reference
description: This skill should be used when the user asks for "Infisical CLI reference", "all Infisical commands", "Infisical CLI flags", "Infisical environment variables", "infisical command list", or needs the full command/flag/env-var reference for the Infisical CLI.
disable-model-invocation: true
---

# Infisical CLI Reference

Command, flag, and environment-variable reference, checked against the CLI `--help` output of release 0.45.22, the source changes of 0.46.00 (both 2026-12-15) and https://infisical.com/docs/cli/reference. Some newer subcommands are only named here; read their `--help`. For task-oriented usage see the `cli-recipes`, `secret-scanning`, and `ci-cd-auth` skills.

Flags and commands that need a recent binary are tagged with the version that introduced them; run `infisical --version` and `infisical <cmd> --help` before relying on one.

## Command index

| Command | Purpose |
|---------|---------|
| `infisical login` | Authenticate (user or machine identity) |
| `infisical login status` | Report session/credential validity |
| `infisical logout` | End a login session and revoke it on the server (>= 0.43.134) |
| `infisical profile` | Named login profiles: several orgs, accounts, instances (>= 0.43.134) |
| `infisical org` | List organizations; change the one a profile uses (>= 0.43.134) |
| `infisical init` | Link the current dir to a project (`.infisical.yaml`) |
| `infisical secrets-manager` (alias `sm`) | Secrets Management: `run`, `secrets` (incl. `export`), `folders`, `dynamic-secrets`, plus `projects` and `environments` (>= 0.45.0) |
| `infisical run`, `secrets`, `export`, `dynamic-secrets` | Legacy top-level forms: hidden from `--help`, still work |
| `infisical scan` | Scan code/git history for hardcoded secrets |
| `infisical vault` | View/switch the local credential backend |
| `infisical user` | Print a profile token, pick the default profile, change a profile's domain |
| `infisical token` | Renew a machine-identity access token |
| `infisical service-token` | Create service tokens (DEPRECATED) |
| `infisical bootstrap` | Initialize a fresh self-hosted instance |
| `infisical ssh` | Issue SSH credentials/certificates, connect, register hosts |
| `infisical agent` | Daemon that authenticates and renders secrets into files |
| `infisical cert-manager` | `agent`: daemon for certificate lifecycle; also `applications` and `certificates` commands |
| `infisical gateway` | Gateway for private-network access (`start`, `systemd`) |
| `infisical relay` | Relay component (`start`, `systemd`) |
| `infisical proxy` | Caching proxy server for secrets (`start`) |
| `infisical pam` | Privileged access: `accounts get`, `access`, `verify-device` |
| `infisical kmip` | KMIP server (`start`, `systemd`) |
| `infisical agent-vault` (alias `av`) | Run AI agents that hold no credentials behind a proxy (>= 0.43.132) |
| `infisical reset` | Clear all local Infisical config/credentials |

`infisical kms` is **not** a command (KMS is API/UI only).

## Global flags

Every command accepts these.

| Flag | Env var | Notes |
|------|---------|-------|
| `--domain` | `INFISICAL_DOMAIN` | Infisical instance URL (EU Cloud, dedicated, self-hosted); see "Choosing the instance" |
| `--profile` | `INFISICAL_PROFILE` | Login profile for this command only |
| `--org` | `INFISICAL_ORG` | Organization (name, slug or id) for this command only; the profile keeps its own |
| `--silent` | — | Hide update notices and tip/info messages (scripts, CI) |
| `-l`, `--log-level` | — | `trace`, `debug`, `info`, `warn`, `error`, `fatal` |
| `--log-format` | `LOG_FORMAT` | `console`, `plain`, `json` |
| `--log-destination` | `LOG_DESTINATION` | `stderr` (default) or `stdout` |
| `--telemetry` | `INFISICAL_DISABLE_TELEMETRY` / `DO_NOT_TRACK` | Usage telemetry, on by default; set either variable to `1` to opt out |

### Choosing the instance

The CLI picks the Infisical instance in this order:

1. `--domain`
2. `INFISICAL_DOMAIN` (>= 0.43.92), or the older alias listed under Environment variables when `INFISICAL_DOMAIN` is unset
3. `general.domain` in `.infisical.yaml`, or `domain` in a legacy `.infisical.json` (must start with `https://` or `http://`)
4. US Cloud (`https://app.infisical.com`)

`infisical login` uses that choice to pick the instance to log in to. After a user login, commands go to the instance of the profile in use, and a `--domain` / `INFISICAL_DOMAIN` that names a different instance makes the command fail. `INFISICAL_DOMAIN` is an explicit instance choice even for Infisical Cloud URLs (>= 0.43.130).

`infisical agent` ignores `--domain` (set `infisical.address` in its config file). `agent-vault` commands never take the instance from the project config file. `infisical token renew` does not use a profile, so pass `--domain` or set `INFISICAL_DOMAIN` for any instance other than US Cloud.

## login

```
infisical login [--method=<m>] [flags]
```

User logins are stored as a **profile** (see `profile`). Machine-identity logins (any method other than `user`) create no profile; they print an access token that later commands read from `--token` or `INFISICAL_TOKEN`.

| Flag | Env var | Notes |
|------|---------|-------|
| `--method` | — | `user` (default), `universal-auth`, `kubernetes`, `azure`, `gcp-id-token`, `gcp-iam`, `aws-iam`, `oidc-auth`, `jwt-auth` (the 0.45.19 `login --help` omits `jwt-auth` from this list, but its `--jwt` text and the docs name it) |
| `--client-id` / `--client-secret` | `INFISICAL_UNIVERSAL_AUTH_CLIENT_ID` / `..._CLIENT_SECRET` | Universal Auth |
| `--machine-identity-id` | `INFISICAL_MACHINE_IDENTITY_ID` | Required for every method except `user` and `universal-auth` |
| `--service-account-token-path` | `INFISICAL_KUBERNETES_SERVICE_ACCOUNT_TOKEN_PATH` | Kubernetes |
| `--service-account-key-file-path` | `INFISICAL_GCP_IAM_SERVICE_ACCOUNT_KEY_FILE_PATH` | GCP IAM |
| `--jwt` | `INFISICAL_JWT` | `oidc-auth` / `jwt-auth` (replaces the deprecated `--oidc-jwt`) |
| `--organization-slug` | — | Scope a machine-identity session to a sub-organization it can reach (default: the org it was created in) |
| `--email` / `--password` / `--organization-id` | `INFISICAL_EMAIL` / `INFISICAL_PASSWORD` / `INFISICAL_ORGANIZATION_ID` | Direct user login, no prompts |
| `--interactive`, `-i` | — | Terminal prompts (no browser) |
| `--save-as <name>` | — | Store this user login under a profile name you choose (>= 0.43.134) |
| `--profile <name>` | `INFISICAL_PROFILE` | Sign back in to an existing profile |
| `--plain` | — | Output the raw access token only (no `-o/--output` alternative on `login`) |
| `--clear-domains` | — | Remove saved self-hosted domains from the CLI config, then exit |

`--silent` and `--domain` are global flags (see above).

`infisical login status [--json] [--token=<t>]` — exit `0` if at least one valid session, `1` otherwise. From 0.46.00, an unreadable system keyring no longer ends the command when it already found a token session (such as `INFISICAL_TOKEN`): it reports that session and prints a warning on stderr (with `--json`, also in a `warnings` array).

`infisical logout [--all] [--local-only]` — revoke the profile's session on the server and delete its stored credentials; since 0.44.2 it also removes the offline backup of fetched secrets (the profile itself stays; `--local-only` skips the server call; `--all` covers every profile).

## profile and org

Named login profiles (>= 0.43.134). A profile is one login: an account on one instance plus the organization it uses by default.

```
infisical profile list
infisical profile current [--plain]          # which profile applies here, and why
infisical profile create <name> [--org <o>] [--pin] [--use]   # another org, same login (>= 0.43.135; `profile new` in 0.43.134)
infisical login --save-as <name>             # another account or instance
infisical profile use <name>                 # default for this machine (user switch = same, with a picker)
eval "$(infisical profile pin <name>)"       # this terminal only (sets INFISICAL_PROFILE); unpin to undo
infisical profile bind [<name>] [<path>]     # a directory tree; stored in your CLI config, never in the repo
infisical profile unbind [<path>]
infisical profile set-org [<org>]            # same as: infisical org switch [<org>]
infisical profile rename <name> <new-name>
infisical profile delete <name> [--local-only]
infisical org list
```

A command uses the first that is set: `--profile` > `INFISICAL_PROFILE` (pin) > a bound directory > the default profile. In scripts and CI set `INFISICAL_PROFILE` or pass `--profile`; `pin` only prints an `export` line for a shell to evaluate.

## init

```
infisical init [--project-id <id>]    # writes .infisical.yaml; --project-id skips the pickers
```

`.infisical.yaml` (>= 0.43.145):

```yaml
version: 1
general:
  domain: https://eu.infisical.com      # optional
secrets-management:
  project-id: <project-id>
  environment: dev                      # >= 0.44.8, as are the two keys below
  secret-path: /backend
  overrides:
    git-branch:
      - branch: main
        environment: prod
```

A legacy `.infisical.json` (`workspaceId`, `defaultEnvironment`, `gitBranchToEnvironmentMapping`, `defaultSecretPath`, `domain`) is still read. The CLI searches the current directory and then each parent, preferring the YAML file within a directory; it does not read `.infisical.yml`. The file is committed to git, so anyone who can edit it can redirect the CLI; the CLI prints a warning naming the host each time it uses the domain from the file.

Resolution order:

- Project: `--projectId` > `INFISICAL_PROJECT_ID` > config file. Under machine-identity auth `run`, `export` and `secrets` do not read it from the file.
- Environment: `--env` > `INFISICAL_ENVIRONMENT` > git-branch override > default environment > `dev`.
- Folder: `--path` > `INFISICAL_SECRET_PATH` > `secret-path` / `defaultSecretPath` > `/`.

## secrets-manager run

```
infisical secrets-manager run [flags] -- <command>
infisical secrets-manager run [flags] --command="<chained shell>"
```

Flags: `--env`/`-e` (def `dev`), `--path` (def `/`, repeatable; **the last `--path` wins** when a secret exists in several), `--recursive` (also sub-folders of each path), `--projectId`, `--token`, `--tags`/`-t`, `--expand` (def `true`), `--include-imports` (def `true`), `--secret-overriding` (def `true`), `--watch`, `--watch-interval <sec>` (def `10`, minimum `5`), `--command`/`-c`, `--project-config-dir`.

Secrets override variables already set in the shell; `HOME`, `PATH`, `PS1`, `PS2`, `PWD`, `EDITOR`, `XAUTHORITY`, `USER`, `TERM`, `TERMINFO`, `SHELL`, `MAIL`, `XDG_*` and `LC_*` are never injected.

## secrets-manager secrets and folders

```
infisical secrets-manager secrets get [NAME...] [--env --path --recursive --projectId --token -t/--tags -o yaml|json|dotenv --plain --expand --include-imports --secret-overriding]
infisical secrets-manager secrets create <NAME=VALUE...> [--file <path>] [--type shared|personal] [--tag <t>]... [--show-values] [-o ...]   # fails if a name exists; NAME=@file
infisical secrets-manager secrets update <NAME=VALUE...> [same flags]      # fails if a name does not exist
infisical secrets-manager secrets delete <NAME...> [--type personal|shared] [-y|--yes]   # default: personal
infisical secrets-manager folders get [name] [--env --path --projectId -o]
infisical secrets-manager folders create <name> [--path <parent> --description]
infisical secrets-manager folders update <name> [--name <new> --description]
infisical secrets-manager folders delete <name> --projectId <id> [--path <parent>] [-y|--yes]
```

Deletes ask the user to confirm; without a terminal they fail with `confirmation_required` unless `--yes` is passed.

Legacy forms, hidden from help but working:

```
infisical secrets set <KEY=VALUE...> [--file <path>]     # create or update; no secrets-manager equivalent
infisical secrets delete <KEY...>                        # no confirmation prompt
infisical secrets folders [get|create|delete] --path=<p> [--name=<n>]
infisical secrets generate-example-env > .example-env
infisical secrets agent-proxy start|connect|run          # brokers credentials onto an AI agent's requests (>= 0.43.105)
```

`--plain` on the **listing** is deprecated: use `-o/--output dotenv|json|yaml`. `--plain` on `secrets get` is not deprecated; `-o/--output` works there too. Writes hide values in the result table unless `--show-values` is passed.

`secrets agent-proxy`: `start` runs the MITM proxy (`--port` def `17322`, `--unmatched-host allow|block`); `connect --proxy <host:port> -- <agent>` launches an agent behind it; `run -- <agent>` starts an OS-sandboxed agent on this machine (`--allow-host/--allow-read/--allow-write`, `--no-sandbox` turns the sandbox off).

## secrets-manager secrets export

```
infisical secrets-manager secrets export [-f|--format=dotenv|dotenv-export|dotenv-eval|json|yaml|csv] [-o|--output-file=<f>] [--template=<f>] \
                 [--env --path --projectId --tags --expand --include-imports --secret-overriding --token]
```

- `dotenv` writes `KEY='value'`, `dotenv-export` adds `export`; neither escapes quotes inside values. `dotenv-eval` (>= 0.43.98) quotes values so the output is safe for `eval` or `source`. No format escapes secret *names*, so load into a shell only when every name is a valid shell variable name.
- `-o`/`--output-file` takes a file or a directory; in a directory the CLI writes `.env`, `secrets.json`, `secrets.csv` or `secrets.yaml` depending on `--format`.
- `--template=<file>` renders a Go template with the Infisical Agent's template functions (such as `listSecrets` and `getSecretByName`) and ignores every other flag except `--token`.
- There is no `--recursive` flag (`run` and `secrets get` have one).
- The command path is `secrets export` under `secrets-manager` since 0.45.2; the legacy `infisical export` still works.

## dynamic-secrets

```
infisical secrets-manager dynamic-secrets [--env --path --projectId --project-slug --token -o yaml|json|dotenv]
infisical secrets-manager dynamic-secrets lease create <name> [--ttl --plain|-o yaml|json|dotenv -p/--path --projectId --project-slug --kubernetes-namespace --principals]
infisical secrets-manager dynamic-secrets lease list   <name>
infisical secrets-manager dynamic-secrets lease renew  <lease-id> [--ttl]
infisical secrets-manager dynamic-secrets lease delete <lease-id> [-y|--yes]
```

`--ttl` takes a duration with a unit (`30m`, `1h`); a bare number is read as milliseconds. `lease create --plain` is not deprecated; `-o/--output` is the structured alternative.

## scan

```
infisical scan [-s --source] [-c --config] [-b --baseline-path] [-r --report-path]
               [-f --report-format=json|csv|sarif] [--exit-code=1] [--redact] [-v --verbose] [--no-color]
               [--confidence=low|medium|high] [--platform=github|gitlab|azuredevops|bitbucket]
               [--no-git] [--log-opts] [--max-target-megabytes] [--pipe] [--follow-symlinks]
infisical scan git-changes [--staged] [--confidence=...] [-v]
infisical scan install --pre-commit-hook
```

- `--confidence` (>= 0.43.136, default `medium`): lowest confidence reported; findings from rules that set no confidence are always reported.
- `--redact` hides secret values in **verbose output only**; a report written with `--report-path` still contains the secrets.
- Config order: `--config` > `INFISICAL_SCAN_CONFIG` > `.infisical-scan.toml` in `--source` > built-in rules. Turn the installed hook off with `git config hooks.infisical-scan false`.

## vault / user / token / reset

```
infisical vault                 # show where login credentials are stored
infisical vault set [file|auto]
infisical user switch           # pick the default profile (same as profile use)
infisical user update domain    # interactive: point a profile at another instance (clears its credentials)
infisical user get token [--plain]
infisical token renew <ua-access-token>      # needs --domain / INFISICAL_DOMAIN off US Cloud
infisical reset [--local-only]  # revoke all profile sessions, delete ~/.infisical and stored credentials
```

Vault backends: `auto` (default) is the system keyring (macOS Keychain, Windows Credential Manager, Secret Service on Linux) and falls back to `file` by itself when the keyring cannot be written; `file` keeps credentials encrypted in `~/infisical-keyring`. There is no `keychain` value. `vault set` removes every profile, the default profile and every directory binding, so log in again afterwards.

## bootstrap

```
infisical bootstrap --domain --email --password --organization
                    [--ignore-if-bootstrapped] [--output=json|k8-secret]
                    [--k8-secret-template --k8-secret-name --k8-secret-namespace] [--setup-token <t>]
```
Env vars: `INFISICAL_DOMAIN` (for `--domain`), `INFISICAL_ADMIN_EMAIL`, `INFISICAL_ADMIN_PASSWORD`, `INFISICAL_ADMIN_ORGANIZATION`, `INSTANCE_SETUP_TOKEN` (for `--setup-token`, >= 0.45.15; required when the instance itself sets `INSTANCE_SETUP_TOKEN`).

## ssh

```
infisical ssh connect  [--hostname --login-user --write-host-ca-to-file --out-file-path --token]
infisical ssh add-host --projectId --hostname [--alias --configure-sshd
                       --write-user-ca-to-file --user-ca-out-file-path --write-host-cert-to-file --force --token]
infisical ssh issue-credentials --certificateTemplateId <id> [--principals --ttl --certType <type> --keyAlgorithm --keyId --outFilePath --addToAgent --token]
infisical ssh sign-key  --certificateTemplateId <id> (--publicKey <key> | --publicKeyFilePath <file>) [--principals --ttl --certType --keyId --outFilePath --token]
```

## agent and cert-manager

```
infisical agent --config agent-config.yaml           # default config path
infisical cert-manager agent --config certificate-agent-config.yaml [-v]
```

The Infisical Agent authenticates as a machine identity and renders secrets (or certificates) into files for an application, without `run`. Everything — auth method, sinks, templates, instance address (`infisical.address`) — lives in the YAML config; `INFISICAL_AGENT_CONFIG_BASE64` (base64 of the YAML) takes precedence over `--config`. The agent can also run as a system service (`infisical agent service`, >= 0.44.4).

## gateway, relay, proxy, kmip

```
infisical gateway start [name] --token <t> | --enroll-method token|aws|gcp|kubernetes [--gateway-id --domain --target-relay-name --listen-address --bind]
sudo infisical gateway systemd install|uninstall <name> ...
infisical relay start --type org|instance --name <n> --host <h> --token <t> | --enroll-method token|aws [--relay-id --domain]
sudo infisical relay systemd install|uninstall <name> ...
infisical proxy start [--domain <url>] [--listen-address <host:port>] [--enable-event-subscriptions --client-id --client-secret] [--tls-enabled --tls-cert-file --tls-key-file]
infisical kmip start <server-name> --enroll-method token|aws --token <t> --domain <url> [--hostnames-or-ips --listen-address --certificate-ttl]
sudo infisical kmip systemd install|uninstall <server-name> ...
```

Deprecated: `gateway start --relay` (use `--target-relay-name`). `--domain` here is the command's own flag for the instance.

## pam

```
infisical pam accounts get [folder | folder/account] [-o yaml|json]      # what you can access (>= 0.45.15)
infisical pam access <folder/account> [--duration 1h] [--reason <text>] [--proxy] [--port N] [--target <host>] \
                     [--mfa-session <id>] [--no-approval-request] [-- <command>]
```

With `-- <command>` the command runs once, the session ends with it, and the CLI exits with its exit code. Without a terminal nothing prompts: an account that needs approval gets an access request filed. Since 0.45.15 every PAM command also runs as a machine identity (`--token` / `INFISICAL_TOKEN`, or `--auth-method` with that method's credentials), and `pam agentic access` is **removed** — agents call `pam accounts get` and `pam access` directly.

## agent-vault

```
infisical agent-vault proxy [--proxy-token <t>] [--port 17323] [--listen-host <ip>] [--data-dir <d>]
infisical agent-vault run (--access-bundle <name> --project-id <id> | --session-token <t>) --proxy <host:port> \
                          [--ca-fingerprint --ttl 8h --keep-session --no-proxy --no-skills --no-mcp-servers] -- <agent command>
```

- The proxy starts from a proxy token (`--proxy-token` or `INFISICAL_AGENT_VAULT_PROXY_TOKEN`, the safer choice on a shared host); `--enrollment-token` is no longer used.
- The project of an access bundle comes from `--project-id`, `INFISICAL_AGENT_VAULT_PROJECT_ID` or `INFISICAL_PROJECT_ID`, never from the project config file.
- `run` sets environment variables and starts the agent; unlike `secrets agent-proxy run` it does not sandbox it. Recent releases also install the session's skills into `~/.agents/skills` (linked into Claude Code's skills folder) and add the session's MCP servers when the agent is `claude`; `--no-skills` and `--no-mcp-servers` turn that off.
- Further subcommands: `connect`, `sessions`, `skills`. Agent Vault is a different product from `secrets agent-proxy`.

## Environment variables

| Variable | Purpose |
|----------|---------|
| `INFISICAL_TOKEN` | Machine-identity / service-token auth (auto-detected) |
| `INFISICAL_DOMAIN` | Instance URL for EU / dedicated / self-hosted (= `--domain`); preferred |
| `INFISICAL_API_URL` | Older alias of `INFISICAL_DOMAIN`, still read when `INFISICAL_DOMAIN` is unset |
| `INFISICAL_PROFILE` | Login profile to use (set by `eval "$(infisical profile pin <name>)"`) |
| `INFISICAL_ORG` | Organization for the command (= `--org`) |
| `INFISICAL_PROJECT_ID` | Project (= `--projectId`); needed for machine-identity auth |
| `INFISICAL_ENVIRONMENT` | Environment slug when `--env` is not passed |
| `INFISICAL_SECRET_PATH` | Folder when `--path` is not passed |
| `INFISICAL_DISABLE_UPDATE_CHECK` | `true` to skip version checks (use in CI/prod) |
| `INFISICAL_CUSTOM_HEADERS` | Space-separated `name=value` extra HTTP headers (reverse-proxy auth) |
| `INFISICAL_SCAN_CONFIG` | Path to a scan TOML config |
| `INFISICAL_AGENT_CONFIG_BASE64` | Base64 agent config instead of `--config` |
| `INFISICAL_AGENT_VAULT_PROXY_TOKEN` / `..._PROXY_ADDRESS` / `..._PROJECT_ID` | Agent Vault proxy token, proxy address, project |
| `INFISICAL_UNIVERSAL_AUTH_CLIENT_ID` / `..._CLIENT_SECRET` | Universal Auth credentials |
| `INFISICAL_MACHINE_IDENTITY_ID` | Native cloud auth methods |
| `INFISICAL_JWT` | OIDC / JWT auth |
| `INFISICAL_EMAIL` / `INFISICAL_PASSWORD` / `INFISICAL_ORGANIZATION_ID` | Direct user login |
| `INFISICAL_ADMIN_EMAIL` / `INFISICAL_ADMIN_PASSWORD` / `INFISICAL_ADMIN_ORGANIZATION` | Bootstrap |
| `LOG_FORMAT` / `LOG_DESTINATION` | Log format and destination |

## Deprecations

- **Service tokens** (`infisical service-token create`) — use machine identities instead.
- **`--raw-value`** — replaced by `--plain`.
- **`infisical secrets --plain`** (listing) — use `-o/--output`.
- **`login --oidc-jwt`** — use `--jwt`.
- **`profile set-org --org-id`** / `org switch --org-id` — pass the organization as an argument.
- **`gateway start --relay`** — use `--target-relay-name`.
- **Top-level `run`, `secrets`, `export`, `dynamic-secrets`** — hidden legacy forms of `secrets-manager`; they keep working.
- **`pam agentic access`** — removed in 0.45.15; use `pam access`.
- **`.infisical.json`** — still read; `init` now writes `.infisical.yaml`.
- `infisical agent` **is** a current command (the Infisical Agent daemon); `infisical kms` is not — KMS is API/UI only. Verify any other command with `infisical <cmd> --help` against your binary.
