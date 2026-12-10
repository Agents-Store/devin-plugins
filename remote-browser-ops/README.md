# remote-browser-ops (Devin plugin)

A throwaway Chrome for an agent on a remote Linux server. A person signs in to it through a password-protected screen link (a quick tunnel), then the agent or a subagent drives the signed-in browser over CDP with short, predictable commands, and removes everything at the end. For consoles that only a person can sign in to: store consoles, cloud consoles, SaaS admin panels.

## Install

Copy this directory's contents into your Devin plugin directory. The manifest (`.devin-plugin/plugin.json`) is metadata only — Devin discovers `skills/` from disk, not from a manifest pointer.

## Skills (3)

- `browser-driving` — Drive a signed-in remote Chrome one command at a time with rbrowser drive: find controls by accessible role and name, read one region with an aria snapshot, fill labelled fields, tick radios and checkboxes, verify every write, take a screenshot for the person, pick a tab. Use after a remote-browser session is signed in, when filling forms in a web console, clicking through a multi-step settings page, reading values off a dashboard or collecting a page's text, or when a click "did not work" and the agent is tempted to guess selectors. Russian: «заполни форму в консоли», «нажми кнопку на странице», «сними скриншот страницы», «найди поле по названию».

- `examples` — Worked walkthroughs of the remote-browser-ops plugin with demo data: filling a store listing form in a developer console after the person signs in, a read-only audit of a cloud console's billing page, a bulk edit in a SaaS admin panel split across parallel subagents, and a no-sign-in screenshot run. Use when the user asks for "an example of the remote browser", "show me how a sign-in link session works step by step", "walk me through using a subagent to drive a console", or «покажи пример сессии удалённого браузера», «пример: я вхожу по ссылке, а агент заполняет форму».

- `remote-browser` — Give an agent on a remote Linux server a browser that a person has signed in to. Starts a throwaway Chrome in Docker, hands the person a password-protected screen link (a quick tunnel) to sign in themselves, including 2FA, then lets the agent or a subagent drive the signed-in browser over CDP and removes everything at the end. Use when a task needs a web console that only a person can sign in to (a store console, a cloud console, a SaaS admin panel), when Claude in Chrome is not an option because the agent runs headless on a server, when the Playwright MCP servers will not start as root, or when the user asks to "open a browser on the server", "let me sign in and you continue", "do this in the console for me", "give me a link to sign in". Russian: «открой браузер на сервере», «дай ссылку, я зайду сам», «зайду в консоль, дальше ты», «поработай в консоли под моим входом».


## Not carried over

- 1 agent(s) — Devin plugins do not support agents
- 3 command(s) — Devin plugins do not support commands

## Source

Canonical: https://github.com/agents-store/claude-public-plugins/tree/main/plugins/remote-browser-ops
