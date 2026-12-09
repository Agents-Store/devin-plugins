# Files and formats

## Machine config

`~/.config/agents-store/skillhub.json`, or the path in `SKILLHUB_CONFIG`:

```json
{
  "registry": "https://skills.example.com",
  "skillsRepo": "git@example.com:acme/skills.git",
  "checkout": "~/skills-repo",
  "signingKey": "~/.config/agents-store/skills-signing-key"
}
```

`signingKey` is optional for everything except publishing: the path of an SSH private key file, or of a public key file whose private half ssh-agent holds (`~` is expanded; any other path must be absolute). The library publishes only commits signed with a key from its allowed-signers list, so `skillhub-publish.sh --yes` refuses without it. The plugin never creates the key: `ssh-keygen -t ed25519 -f <path> -C <label>`. The line for the administrator is `<label> namespaces="git" <public key>` and is printed by `skillhub-setup.sh`.

`registry` (an `https://` URL: the key is sent to it) is passed to the CLI as `AGENTS_STORE_REGISTRY` and decides which registry every call talks to, even when the environment names another one. The key is never stored here: it belongs to `agents-store auth set <key> --registry <registry>` (or the `AGENTS_STORE_TOKEN` variable).

## Project list

`<project>/.agents-store-skills.json`:

```json
{
  "skills": [
    "library/code-review-helper",
    "library/release-notes@1.4.0"
  ]
}
```

One entry per string. The shelf is `^[a-z0-9][a-z0-9_-]*$`, the skill `^[a-z0-9][a-z0-9._-]*$`, an optional `@<version>` matches `^[0-9A-Za-z][0-9A-Za-z._-]*$`. Any other entry stops the whole sync before it touches anything.

## shelves.json (skills repository root)

```json
{ "shared": "library", "clients": ["acme-corp", "demo-client"] }
```

The skills are stored as `skills/<shelf>/<skill>/SKILL.md` (and any references next to it).

## The marker

The CLI writes `<project>/.claude/skills/<skill>/.skillhub/metadata.json` with at least `registry`, `namespace`, `slug` and `version`. The sync trusts only this file to decide that a folder came from the library; without it the folder is the project's own.

## SKILL.md frontmatter

```yaml
---
name: demo-skill
description: What it does and when to use it, with the phrases people really type.
---
```

`name` must match `^[a-z0-9][a-z0-9._-]{0,63}$`.
