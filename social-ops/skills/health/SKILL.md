---
name: health
description: Use when a brand's social posting may be broken - "check social health", "why was the post not published", "is Instagram still connected", "the post is stuck in the queue", "проверь соцсети", "пост не вышел". Runs social.py health for the brand and explains each stuck post, failed post and disconnected channel with what to do.
---

# Check a brand's health

`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py" health` checks the brand's channels (channels.json) and its
posts of the last three days. Exit code 0: all good. Exit code 1: one line per problem.

| Problem | What it means | What to do |
|---|---|---|
| `stuck` | the post's time passed 20 minutes ago and Postiz still has it queued | Postiz's workers are down or behind: the ops runbook of the Postiz instance (its Temporal and worker containers) |
| `error` | the network refused the post; the line carries its message | read the message: an expired or revoked token means the channel is disconnected (next row); a text or picture refused by the network means editing the post in Postiz and setting a new time |
| `disconnected` | the channel is disabled, needs a new sign-in or is gone from Postiz | delete the channel in Postiz and add it again inside the brand's group (reconnecting in place is unreliable, Postiz issue #2384), then `social.py channels --customer <slug> --yes` |

Report the problems in plain words with the action for each. Nothing in this skill changes posts or channels by
itself.
