---
name: ai-assist
description: "Dokploy's built-in AI features - wiring an LLM provider into the Dokploy server (OpenAI, Anthropic, Gemini, Ollama, OpenRouter), having ai-analyzeLogs explain a failed build or runtime log, or getting Docker Compose suggestions from ai-suggest for something to deploy. Use when the user wants to set up, test or use Dokploy AI, or its AI analysis is not working. Not for only reading logs (read-logs), the full failed-deploy walkthrough (debug-deploy) or checking the MCP connection (setup)."
---

# Dokploy AI Assistant Integration

Dokploy v0.29 introduced an **AI router** that lets the server call out to an LLM provider to (a) analyse build or runtime log text and (b) generate Docker Compose suggestions for something you want to deploy. The `ai-*` MCP tools are how plugins drive that integration.

This skill teaches: which providers Dokploy supports, how to wire one up, how to invoke the two flagship endpoints (`analyzeLogs` and `suggest`), and what to do when AI is **not** configured.

> The AI router calls run **on the Dokploy server**, not locally — Dokploy holds the provider credentials. The MCP tools just orchestrate.

---

## Tool inventory

| Tool | Purpose |
|---|---|
| `mcp__plugin_dokploy-dev_dokploy__ai-getEnabledProviders` | List provider integrations that are *both* configured and enabled. If empty, no AI is available |
| `mcp__plugin_dokploy-dev_dokploy__ai-getModels` | List models a candidate endpoint advertises. Takes `{ apiUrl, apiKey }` (NOT `aiId`) |
| `mcp__plugin_dokploy-dev_dokploy__ai-getAll` | List all configured providers (enabled or not) |
| `mcp__plugin_dokploy-dev_dokploy__ai-one` | Read one provider's config (Dokploy 0.31+ returns `apiKey` as `********`). The published MCP also lists `ai-get`, but 0.31 servers removed that endpoint — use `ai-one` |
| `mcp__plugin_dokploy-dev_dokploy__ai-create` | Add a new provider (API key + model + endpoint) |
| `mcp__plugin_dokploy-dev_dokploy__ai-update` | Update an existing provider's config |
| `mcp__plugin_dokploy-dev_dokploy__ai-delete` | Remove a provider |
| `mcp__plugin_dokploy-dev_dokploy__ai-testConnection` | Validate a candidate payload BEFORE saving. Takes `{ apiUrl, apiKey, model }` (NOT `aiId`) |
| `mcp__plugin_dokploy-dev_dokploy__ai-getCustomProviders` | List org-defined custom provider presets (v0.29.13+) |
| `mcp__plugin_dokploy-dev_dokploy__ai-saveCustomProviders` | Save org custom provider presets: `{ providers }` |
| `mcp__plugin_dokploy-dev_dokploy__ai-deploy` | Create a Compose service from one `ai-suggest` result: `{ environmentId, id, name, description, dockerCompose, envVariables, serverId?, domains?, configFiles? }` (`envVariables` is one string). It does not start the stack |
| `mcp__plugin_dokploy-dev_dokploy__ai-analyzeLogs` | **Headline feature:** summarise log **text you pass in** with the configured LLM, return root-cause + suggested fix. Signature: `{ aiId, logs, context: "build"\|"runtime" }` — NOT `{ deploymentId }` |
| `mcp__plugin_dokploy-dev_dokploy__ai-suggest` | Generate up to 3 deployment suggestions (Docker Compose, env values, domains) for an app or need described in `input`. Signature: `{ aiId, input, serverId? }`. It does not diagnose an existing deployment |

---

## Step 1 — Check whether AI is already configured

Always do this first. If a provider already exists and is enabled, skip ahead to Step 3.

```
mcp__plugin_dokploy-dev_dokploy__ai-getEnabledProviders
```

| Response | Meaning |
|---|---|
| Non-empty array | At least one provider is live — record the `aiId` of the one you'll use |
| Empty array | No provider is enabled — either no provider exists, or all are disabled. Continue to Step 2 |

Cross-check with `ai-getAll` if the enabled list is empty — there may be providers configured but turned off (`isEnabled: false`).

---

## Step 2 — Configure a provider (only if none enabled)

Dokploy picks a client from the `apiUrl` (native ones for OpenAI, Azure, Anthropic, Mistral, Ollama and others); any other URL is treated as OpenAI-compatible. Common choices:

| Provider | `apiUrl` value | Notes |
|---|---|---|
| OpenAI | `https://api.openai.com/v1` | Use models like `gpt-4o-mini` for cost/speed |
| Anthropic | `https://api.anthropic.com/v1` | Supported natively, no proxy needed |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | OpenAI-compatible endpoint exposed by Google |
| OpenRouter | `https://openrouter.ai/api/v1` | Single key, many models — convenient for mixing |
| Groq | `https://api.groq.com/openai/v1` | Cheap & fast for log triage |
| Ollama (self-hosted) | `http://<host>:11434` (no `/v1`) | No API key required; model must be pulled on the Ollama host |
| Self-hosted (vLLM, LM Studio, etc.) | provider-specific | Same shape — OpenAI-compatible |

### Test, then create the provider

Through the published MCP, `ai-testConnection` and `ai-getModels` take the **candidate payload** (`apiUrl` + `apiKey`), not an `aiId` — so test BEFORE saving:

```
1. mcp__plugin_dokploy-dev_dokploy__ai-testConnection
   → { apiUrl: "https://api.openai.com/v1", apiKey: "<secret>", model: "gpt-4o-mini" }
   → returns { success: true, message }; a failed test is a 400 error with the provider's message

2. mcp__plugin_dokploy-dev_dokploy__ai-create        # only after the test passes
   → {
       name: "openai-prod",
       apiKey: "<secret>",
       apiUrl: "https://api.openai.com/v1",
       model: "gpt-4o-mini",
       isEnabled: true
     }
   → returns { aiId }

3. (optional) mcp__plugin_dokploy-dev_dokploy__ai-getModels
   → { apiUrl: "https://api.openai.com/v1", apiKey: "<secret>" }   # NOT aiId
   → returns the endpoint's model list; useful if you want to switch the chosen model
```

If `testConnection` returns an error, do not move on. Common causes:

- Wrong `apiUrl` (missing `/v1` on an OpenAI-compatible endpoint, or `/v1` added to an Ollama one).
- Invalid / expired API key.
- Self-hosted endpoint not reachable from the Dokploy server's network namespace.

Disable rather than delete a misconfigured provider with `ai-update` `{ aiId, isEnabled: false }` — the configuration stays for a later fix.

On Dokploy 0.31.3+, changing a provider's `apiUrl` with `ai-update` also requires sending the API key again; without it the call fails with a 400.

---

## Step 3 — Analyse a failed deployment

This is the canonical workflow used by the [`debug-deploy`](../debug-deploy/SKILL.md) skill and the `/dokploy-dev:analyze` command. **`ai-analyzeLogs` does not fetch logs for you — you fetch the text first** (via the [`read-logs`](../read-logs/SKILL.md) skill) and pass it in.

```
1. Pick an enabled provider
   aiId = first entry from  mcp__plugin_dokploy-dev_dokploy__ai-getEnabledProviders

2. Fetch the log text (read-logs skill)
   build failure   → mcp__plugin_dokploy-dev_dokploy__deployment-readLogs { deploymentId, tail: 1000 }   → context: "build"
   app runtime     → mcp__plugin_dokploy-dev_dokploy__application-readLogs { applicationId, tail: 500 }   → context: "runtime"
   compose runtime → loop compose-readLogs per container, concatenate                 → context: "runtime"

3. Analyse
   mcp__plugin_dokploy-dev_dokploy__ai-analyzeLogs
     → { aiId, logs: "<the text from step 2>", context: "build" | "runtime" }
     → returns a root-cause summary + suggested fix

4. Apply the suggested fix
   → Update env vars / build type / Dockerfile / domain config, then `application-redeploy` / `compose-redeploy`
```

The response is a free-form LLM summary. Read it critically — the LLM doesn't *know* your codebase, only the log text you sent. If the suggestion contradicts what the log clearly shows, trust the log.

### Cost / latency note

You control how much log goes to the LLM via the `tail` parameter when you fetch it. A stuck container restarting for hours can produce huge logs — keep `tail` modest (e.g. 500–1000) or use `search` to pre-filter to error lines before passing the text to `ai-analyzeLogs`, so you don't blow past the provider's context window.

---

## Step 4 — Compose suggestions (`ai-suggest`)

`ai-suggest` answers "what should I deploy, and with which Compose file?". It is **not** an advisor for an existing app: it cannot review a health check, Traefik labels or a failed run (use Step 3 for failures).

```
1. mcp__plugin_dokploy-dev_dokploy__ai-suggest
     → { aiId: "<enabled provider>", input: "<the app or need, e.g. 'Ghost blog with MariaDB'>", serverId?: "<optional>" }
     → returns up to 3 suggestions: { id, name, shortDescription, description, dockerCompose, envVariables, domains, configFiles }

2. Show them to the user and review the chosen one: images and tags, volumes, exposed ports, example passwords.

3. After the user confirms:
   mcp__plugin_dokploy-dev_dokploy__ai-deploy
     → { environmentId, id, name, description, dockerCompose, envVariables: "KEY=VALUE\nKEY2=VALUE2", domains?, configFiles? }
     → creates the Compose service; find it with compose-search, then start it with compose-deploy
```

The Compose file and values are LLM output: replace the generated passwords before deploying.

---

## Fallback: when AI is not available

If you cannot enable a provider (offline server, no budget, policy), the debugging workflow still works without AI — it just falls back to the manual log-grep patterns in [`debug-deploy`](../debug-deploy/SKILL.md) Step 2.

Communicate this to the user explicitly:

> "Dokploy AI is not configured. I'll work through the build log manually. To enable AI-summarised analysis later, configure a provider via `ai-create` (see the `ai-assist` skill)."

Do not block on AI. The plugin must remain useful without it.

---

## Security / privacy considerations

- **Provider sends build logs externally** — build logs can contain env var values from `RUN echo $SECRET >> build.log`-style mistakes. Audit before sending sensitive logs to a third-party LLM.
- **Self-hosted Ollama / vLLM** is the most privacy-preserving option for regulated workloads.
- **API keys live in Dokploy** — on 0.31+, `ai-getAll` leaves the key out and `ai-one` returns `********`. Rotate with `ai-update` if you suspect leakage.
- **No per-call record** — do not rely on `auditLog-all` to track `ai-analyzeLogs` / `ai-suggest` usage or cost; check the provider's own usage page.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `ai-getEnabledProviders` empty after `ai-create` | Provider created with `isEnabled: false` | `ai-update { aiId, isEnabled: true }` |
| `ai-testConnection` ok but `ai-analyzeLogs` times out | Log too large for provider context window | Switch to a larger-context model via `ai-update`, or truncate the log |
| `ai-analyzeLogs` returns generic advice | Log was empty or only contained Dokploy framing | Confirm the deployment actually produced output — check `deployment-all`'s `logPath` |
| 401 / 403 from `analyzeLogs` only | Provider key revoked or org rate-limited | Re-test with `ai-testConnection`; rotate key |
| Tool not found (`mcp__plugin_dokploy-dev_dokploy__ai-…`) | `DOKPLOY_ENABLED_TAGS` or a `DOKPLOY_TOOL_PRESET` is filtering it out — **no preset includes `ai`** | Add `ai` to `DOKPLOY_ENABLED_TAGS` (it overrides the preset) in `.mcp.json` `env`, or use the default preset `all` |
| Dokploy is older than v0.29 | AI router not yet present | Upgrade Dokploy server; the official `@dokploy/mcp` requires v0.29+ for the `ai` router. Custom provider presets (`ai-getCustomProviders`/`ai-saveCustomProviders`) need >= v0.29.13 |

---

## See also

- [`debug-deploy`](../debug-deploy/SKILL.md) — chains `ai-analyzeLogs` into the broader failure workflow
- [`api-reference/references/ai-and-debugging.md`](../api-reference/references/ai-and-debugging.md) — REST API surface for the `ai` router
- `/dokploy-dev:analyze` command — one-shot wrapper around `ai-analyzeLogs` for the most recent failed deploy
