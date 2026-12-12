# Project Infrastructure

Use these commands for infrastructure attached to a Vercel project: cache, cron jobs, deploy hooks, Git connections, Edge Config, redirects, custom environments, and rolling releases.

## Cache

```bash
vercel cache purge --type cdn --yes
vercel cache invalidate --tag mytag
vercel cache dangerously-delete --tag old-data --yes
```

`dangerously-delete` is destructive. Confirm intent before running it.

## Cron Jobs

```bash
vercel crons ls --format json
vercel crons add --path /api/cron --schedule "0 10 * * *"
vercel crons run /api/cron
```

`vercel crons add` writes to `vercel.json`; do not run it when the user only asked for inspection.

## Deploy Hooks

```bash
vercel deploy-hooks ls --format json
vercel deploy-hooks create cms-rebuild --git-branch main
vercel deploy-hooks delete <hook-id>                            # needs approval
vercel deploy-hooks delete <hook-id> --confirm-name <hook-id>   # only after the user approved
```

Deploy hook URLs can trigger deployments. Treat them as secrets when presenting output.

## Git Connection

```bash
vercel git connect
vercel git connect https://github.com/user/repo.git
vercel git disconnect --project <project> --confirm-name <project>   # only after the user approved
```

Verify the linked project and scope before changing Git connections.

## Global Config (formerly Edge Config)

```bash
vercel global-config list --json
vercel global-config create flags --items '{"enabled":true}' --json
vercel global-config inspect flags --json
vercel global-config items flags --json
vercel global-config update flags --patch '{"items":[{"operation":"upsert","key":"enabled","value":false}]}' --json
vercel global-config tokens flags --add read-only --json
vercel global-config delete flags --confirm-name flags --scope <team-slug>   # only after the user approved
```

Token values and config contents may be sensitive. Avoid broad dumps unless needed.

## Redirects and Routing

Use `references/routing.md` for route-rule syntax. Redirect-specific commands are available under `vercel redirects`:

```bash
vercel redirects ls
vercel redirects add /old /new --status 308
vercel redirects list-versions
vercel redirects promote <version-id> --yes
```

Routing and redirect changes have separate command groups. Route changes are staged before `vercel routes publish`; redirect changes use redirect versions and promotion.

## Custom Environments

```bash
vercel environments list --json
vercel buy addon customEnvironment 2 --project my-app --yes
vercel buy addon customEnvironment 0 --project my-app --yes
vercel pull --environment=<target>
vercel --environment=<target>
```

`vercel environments` (formerly `vercel target`) lists custom environments for the linked project. `vercel buy addon customEnvironment` updates purchased custom environment capacity for a project via `POST /v1/projects/custom-environments/settings`. Quantity is in packs; each pack adds 5 environments. Use `--project` when the target project is not linked in the current directory. Set quantity to `0` to remove purchased capacity. Aliases include `custom-environment` and `custom-environments`. `deploy`, `build` and `pull` accept `--environment`.

## Rolling Releases

```bash
vercel rolling-release update --enable --advancement-type=automatic --stage=10,5m --stage=50,10m
vercel rolling-release start --deployment=<deployment-url> --yes
vercel rolling-release inspect
vercel rolling-release approve --currentStageIndex=0 --deployment=<deployment-id>
vercel rolling-release abort --deployment=<deployment-id>
vercel rolling-release complete --deployment=<deployment-id>
```

There is no `vercel rolling-release status` command; use `vercel rolling-release inspect` for current details.
