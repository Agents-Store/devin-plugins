# SaaS bulk edit with two subagents

Task: «rename 40 tags in the admin panel; I sign in twice, once per browser».

Two sessions, because two subagents must not fight over one tab:

```bash
rbrowser start --name admin-a --allowed-mail person@example.com --url https://console.example.com/tags
rbrowser start --name admin-b --allowed-mail person@example.com --url https://console.example.com/tags
rbrowser link admin-a --password
rbrowser link admin-b --password
```

The person signs in to both screens (two links, each with its own e-mail code and its own password). The orchestrator dispatches two `browser-operator`
agents with a brief each:

> Session `admin-a`. Task: rename the tags numbered 1 to 20 on the Tags page from the list below. Drive only through
> `rbrowser drive admin-a`. After every rename read the value back. Stop and report at any deletion, payment or consent
> step. Do not stop the session; the orchestrator does.

> Session `admin-b`. The same for tags 21 to 40.

Each agent returns what it did, what it saw and what is left. At tag 17 the console offers «Delete unused tags». The
agent does not click it: it reports «a "Delete unused tags" confirmation appeared at tag 17; I stopped there», and the
orchestrator asks the person.

When both have reported:

```bash
rbrowser stop admin-a
rbrowser stop admin-b
```

removes both sessions and their directories. Each session is stopped by name: `rbrowser stop --all-mine` would also end
every other session of the same user, including those of other agents.
