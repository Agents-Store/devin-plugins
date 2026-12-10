---
name: examples
description: >
  Worked walkthroughs of the remote-browser-ops plugin with demo data: filling a store listing form in a developer
  console after the person signs in, a read-only audit of a cloud console's billing page, a bulk edit in a SaaS admin
  panel split across parallel subagents, and a no-sign-in screenshot run. Use when the user asks for "an example of
  the remote browser", "show me how a sign-in link session works step by step", "walk me through using a subagent to
  drive a console", or «покажи пример сессии удалённого браузера», «пример: я вхожу по ссылке, а агент заполняет форму».
---

# remote-browser-ops examples

All names are demo data: console `https://console.example.com/`, app `Acme Notes`, sessions `listing`, `billing-audit`,
`admin-a` and `admin-b`.

| Scenario | What it shows | Reference |
|---|---|---|
| Store listing form | Start, hand over the link, the person signs in with 2FA, drive a form with verification, a screenshot for the person, stop | [`store-listing-form.md`](references/scenarios/store-listing-form.md) |
| Cloud console audit | A read-only pass over a billing page, text capped, nothing changed, the stop conditions | [`cloud-console-audit.md`](references/scenarios/cloud-console-audit.md) |
| SaaS bulk edit, two subagents | Two sessions at once, one per subagent, a stop at a deletion step | [`saas-bulk-edit.md`](references/scenarios/saas-bulk-edit.md) |
| No sign-in | `--no-tunnel`, render and screenshot a public page | [`no-signin-screenshot.md`](references/scenarios/no-signin-screenshot.md) |

Each walkthrough shows the command, the part of the output that matters and what the agent says to the person next.
