# Platform Operations

Use these commands for account, billing, alerting, and CLI-level operations. Prefer `--json` where supported for automation.

## Alerts

```bash
vercel alerts                                      # linked-project alerts
vercel alerts --all --format json                  # team-wide alerts
vercel alerts --type usage_anomaly --type error_anomaly
vercel alerts inspect <group-id> --format json
```

Alert rules live under `vercel monitors` (formerly `vercel alerts rules`); inspect `vercel monitors --help` before creating or changing rules.

## Usage and Purchases

```bash
vercel billing usage --help
vercel billing usage --since 2026-11-01 --until 2026-11-30
vercel billing usage --since 7d --json
vercel buy --help
```

Billing and purchase commands can change paid account state. Get explicit user confirmation before running mutations such as `vercel buy ...`.

## Tokens

```bash
vercel tokens list --json
vercel tokens create "CI deploy" --json
vercel tokens revoke <token-id>
```

Prefer `VERCEL_TOKEN` for automation. Do not print token values unless the user explicitly needs them and understands the exposure.

## Telemetry and CLI Maintenance

```bash
vercel telemetry status
vercel telemetry enable
vercel telemetry disable
vercel upgrade
vercel whoami --format json
```

`vercel upgrade` changes the installed global CLI. Prefer the project-pinned CLI or package-manager invocation when one exists, unless the user asked to update a global install.

## Other Account Commands

```bash
vercel activity --help
vercel teams --help
```

If an account operation is not available through a first-class command, use `vercel api` as a fallback.
