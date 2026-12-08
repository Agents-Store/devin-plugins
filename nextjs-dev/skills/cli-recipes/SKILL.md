---
name: cli-recipes
description: Next.js 16 command-line recipes — create-next-app, next dev and next build with Turbopack as the default (--webpack to opt out), next start, the built-in bundle analyzer, next upgrade with codemods, and linting now that next lint is removed. Use when the question is which next command, flag or package script to run. Docker packaging is docker-patterns.
---

# Next.js CLI Recipes

Command-line recipes for creating, developing, building, and deploying Next.js applications. Current as of Next.js 16.5; keep `next` at `^16.5.1` or later — any 16.x below 16.4.5 has known vulnerabilities (`npm view next@latest version` shows the latest patch).

## Create a New Project

```bash
npx create-next-app@latest my-app
```

The first prompt asks whether to use the recommended defaults (TypeScript, ESLint, no React Compiler, Tailwind CSS, no `src/` directory, Cache Components, AGENTS.md, agent feedback); answering no walks through each option. Since 16.4 a new App Router project has `cacheComponents` on, so the previous-model route config (`export const revalidate`, `dynamic`) fails the build there; pass `--no-cache-components` when you need the old model.

Non-interactive with the defaults:

```bash
npx create-next-app@latest my-app --ts --tailwind --eslint --app --src-dir --import-alias "@/*" --yes
```

Useful flags (Next.js 16):

| Flag | Purpose |
|------|---------|
| `--biome` / `--no-linter` | Use Biome instead of ESLint, or skip linter setup |
| `--react-compiler` | Enable the React Compiler in the new project |
| `--cache-components` | Enable Cache Components in the new project (default for App Router since 16.4) |
| `--api` | Route-handlers-only project (no UI) |
| `--empty` | Minimal empty project |
| `--agents-md` | Write AGENTS.md + CLAUDE.md for coding agents (default: on) |
| `--skip-install` | Skip installing dependencies |
| `--disable-git` | Skip git initialization |

From a template:

```bash
npx create-next-app@latest --example with-tailwindcss my-app
npx create-next-app@latest --example https://github.com/user/repo my-app
```

## Development Server

Turbopack is the **default bundler** in Next.js 16 for both `next dev` and `next build` — no flag needed. Opt out with `--webpack`. `create-next-app` has no `--webpack` flag (it ignores one), so add it to the `dev` and `build` scripts of the new project.

```bash
# Standard dev server (Turbopack by default in 16+)
next dev

# Opt out of Turbopack
next dev --webpack

# Custom port
next dev -p 4000

# Custom hostname (default is 0.0.0.0)
next dev -H 127.0.0.1

# Attach the Node.js debugger to the correct process (16.1+)
next dev --inspect

# HTTPS (local development)
next dev --experimental-https

# Show verbose output
next dev --verbose
```

Since Next.js 16, dev output goes to `.next/dev`, so `next dev` and `next build` can run concurrently, and a lockfile prevents two `next dev` instances on one project.

## Build for Production

```bash
# Production build (Turbopack by default in 16+)
next build

# Opt out of Turbopack
next build --webpack

# Debug prerender errors with full output
next build --debug-prerender

# Build only a subset of routes (faster iteration on build issues)
next build --debug-build-paths="app/**/page.tsx"
```

Build output appears in `.next/`. For standalone output (Docker), set `output: 'standalone'` in `next.config.ts`.

`next build` still type-checks but **no longer lints** (Next.js 16) — run ESLint or Biome separately. Since 16.3, `typescript@^7` is supported for much faster type checking (`eslint-config-next` still needs the TypeScript 6 API, so with ESLint [install the two side by side](https://nextjs.org/docs/app/api-reference/config/eslint) instead of putting 7 in `typescript`), and Turbopack's filesystem cache makes repeat builds up to 5.5x faster.

The build reports:
- **Route sizes** — JS sent to client per route
- **First Load JS** — Total JS for initial page load
- **Static vs Dynamic** — Which routes are statically generated vs server-rendered

## Start Production Server

```bash
# Start built application
next start

# Custom port
next start -p 4000

# Attach the Node.js debugger (16.2+)
next start --inspect

# Keep-alive timeout for proxied deployments (ms)
next start --keepAliveTimeout 70000
```

Requires `next build` first. Serves the production build with Node.js.

## Linting

**`next lint` was removed in Next.js 16**, and `next build` no longer runs linting. Migrate with the official codemod, then run ESLint (or Biome) directly:

```bash
# Migrate from next lint to the ESLint CLI
npx @next/codemod@canary next-lint-to-eslint-cli .

# Lint with ESLint directly (flat config: eslint.config.mjs)
npx eslint .

# Fix auto-fixable issues
npx eslint . --fix
```

`eslint-config-next` still catches common Next.js issues (incorrect image usage, missing `alt` attributes, incorrect `<link>`/`<script>` usage, accessibility issues), and `@next/eslint-plugin-next` now defaults to ESLint Flat Config. Biome is the supported alternative (`--biome` in create-next-app).

## Type Checking

```bash
# Generate route types, then type-check (recommended for CI)
next typegen && npx tsc --noEmit
```

`next typegen` (15.5+) generates route and `PageProps` types into `.next/types` without running a full build, and also writes `next-env.d.ts`. `next build` includes type checking as well.

## Useful Environment Variables

| Variable | Description | Example |
|----------|-------------|---------|
| `PORT` | Dev/prod server port | `PORT=4000 next dev` |
| `HOSTNAME` | Server hostname | `HOSTNAME=0.0.0.0 next start` |
| `NODE_ENV` | Environment | `development`, `production`, `test` |
| `NEXT_TELEMETRY_DISABLED` | Disable telemetry | `NEXT_TELEMETRY_DISABLED=1` |
| `ANALYZE` | Enable `@next/bundle-analyzer` (webpack builds only — prefer `next experimental-analyze`) | `ANALYZE=true next build --webpack` |
| `NEXT_PUBLIC_*` | Client-side env vars | `NEXT_PUBLIC_API_URL=...` |

## Package Scripts

Typical `package.json` scripts:

```json
{
  "scripts": {
    "dev": "next dev",
    "build": "next build",
    "start": "next start",
    "lint": "eslint .",
    "lint:fix": "eslint . --fix",
    "type-check": "next typegen && tsc --noEmit",
    "format": "prettier --write .",
    "test": "vitest",
    "test:e2e": "playwright test"
  }
}
```

## Bundle Analysis

Use the built-in Turbopack bundle analyzer (16.1+):

```bash
# Interactive treemap UI on port 4000
next experimental-analyze

# Write static analysis files to .next/diagnostics/analyze
next experimental-analyze --output
```

The analyzer filters by route, shows import chains, and provides separate client/server views.

In 16.4 the command is `next analyze` (`experimental-analyze` still works as an alias) and the analyzer keeps snapshots you can compare over time. Name a snapshot when you write output, then stream it as JSON Lines for scripts or coding agents without rebuilding or starting a server:

```bash
next analyze --output --snapshot before     # saves under .next/diagnostics/analyze
next analyze export --snapshot before > bundle-graph.jsonl
```

`next analyze export` also takes `--route <route>` to restrict the export to one route. Source: [next CLI reference](https://nextjs.org/docs/app/api-reference/cli/next), [Next.js 16.4](https://nextjs.org/blog/next-16-4). The Turbopack options (`turbopackGc`, on by default since 16.5, plus lazy dynamic imports, worker threads and additional roots) are in the `performance-optimization` skill.

> `@next/bundle-analyzer` (`ANALYZE=true`) is webpack-based and only works with `next build --webpack`.

## Docker Deployment

```dockerfile
FROM node:22-alpine AS base

FROM base AS deps
WORKDIR /app
COPY package.json pnpm-lock.yaml ./
RUN corepack enable pnpm && pnpm install --frozen-lockfile

FROM base AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN corepack enable pnpm && pnpm build

FROM base AS runner
WORKDIR /app
ENV NODE_ENV=production
RUN addgroup --system --gid 1001 nodejs && adduser --system --uid 1001 nextjs
COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
USER nextjs
EXPOSE 3000
ENV PORT=3000
CMD ["node", "server.js"]
```

Requires `output: 'standalone'` in `next.config.ts`.

## Telemetry

```bash
# Disable telemetry
next telemetry --disable

# Enable telemetry
next telemetry --enable
```

## Upgrading & Codemods

```bash
# Recommended upgrade path (16.1+): built-in upgrade command
next upgrade
next upgrade --revision canary   # or latest / a specific version

# Codemod-driven upgrade (works from any version)
npx @next/codemod@canary upgrade latest

# Run a specific codemod
npx @next/codemod@canary <transform> <path>
```

Key codemods for Next.js 16:
- `middleware-to-proxy` — rename `middleware.ts` to `proxy.ts` with the `proxy` export
- `next-lint-to-eslint-cli` — migrate from the removed `next lint` to the ESLint CLI
- Async API migrations (`params`, `cookies`, `headers`), configuration changes, and deprecated API removals

### Agent-guided Upgrades (16.4, experimental)

`next upgrade --agent` has a coding agent upgrade and verify the app: the command picks the target from a policy, copies the relevant migration guides and Skills into a temporary directory and hands the task to the agent (Claude Code or Codex in an interactive terminal, or it prints the task for another agent). It supports App Router and Pages Router projects, and cannot be combined with `--revision`.

```bash
# Run the newest upgrade tooling even when the app is on an older Next.js
npx next@canary upgrade --agent=latest
npx next@canary upgrade apps/web --agent=security   # from a workspace root, pass the app directory
```

| Policy | Behavior |
|--------|----------|
| `security` (default) | For an affected stable version, picks the latest safe release in the earliest eligible major |
| `latest` | Moves stable, RC, beta and preview apps to npm's `latest`; a canary app to `canary` |
| `experimental-future` | `latest`, then adopts applicable future defaults (currently the Cache Components guide and adoption Skill for App Router apps on 16.3+) |

Two experimental `next.config` options go with it:

```ts
const nextConfig: NextConfig = {
  experimental: {
    agentUpgrade: 'security',   // 'security' (default) | 'latest' | 'experimental-future' | false
    agentFeedback: true,        // opt-in; off by default, on in apps from the recommended create-next-app settings
  },
}
```

- `agentUpgrade` sets the policy used when `--agent` has no value and turns on upgrade reminders during `next dev` and `next build`. It never upgrades by itself: an interactive reminder offers **Upgrade now**, **Skip** and **Skip until next version** (it skips on its own after ten seconds), and a coding agent that hits one reports the available upgrade first. Set `false` to disable reminders. Reminders only exist in versions that support the option, so running the canary CLI does not add them to an older install.
- `agentFeedback` makes `next dev` maintain a managed block in `AGENTS.md` that tells coding agents to collect Next.js problems and, at the end of the task, open anonymized report drafts in your browser. Nothing is sent until you press **Send feedback**; it needs Next.js Telemetry on and does not run in CI. Since 16.5 `next dev` writes the managed `AGENTS.md` blocks (docs rules, upgrade reminders, feedback) on every start, whether or not it detects an agent.

Source: [Upgrade with a coding agent](https://nextjs.org/docs/app/guides/upgrading/agent-upgrade), [`agentUpgrade`](https://nextjs.org/docs/app/api-reference/config/next-config-js/agentUpgrade), [`agentFeedback`](https://nextjs.org/docs/app/api-reference/config/next-config-js/agentFeedback).
