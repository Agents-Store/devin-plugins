# social-ops (Devin plugin)

Organic social posting for a product through a self-hosted Postiz: brand voice from the product's site and code, a monthly plan, weekly drafts kept as files, one approval per brand and week, then a batch scheduled to Facebook and Instagram (X and LinkedIn later). Every publish waits for a person: the week is sent only with the approval code of the texts the person read, a run without a person cannot post, and a guard hook refuses Postiz MCP writes and asks about other Postiz calls. Health check of channels and stuck posts.

## Install

Copy this directory's contents into your Devin plugin directory. The manifest (`.devin-plugin/plugin.json`) is metadata only — Devin discovers `skills/` from disk, not from a manifest pointer.

## Skills (6)

- `approve` — Use when the person reviews the drafted social posts of a brand and wants them scheduled - "show me the drafts", "approve the posts", "schedule the posts of this week", "change the second post and publish the rest", "покажи черновики", "одобряю посты". Shows the dry run of the week, applies the person's edits, marks refused posts, then schedules exactly the texts shown, behind the guard's question.
- `examples` — This skill should be used when the user asks "how do I set up social posting for my product", "connect my brand to Postiz", "draft this week's posts", "approve the posts", "why was the post not published", "check social health", or wants an end-to-end walkthrough of the social-ops plugin.
- `health` — Use when a brand's social posting may be broken - "check social health", "why was the post not published", "is Instagram still connected", "the post is stuck in the queue", "проверь соцсети", "пост не вышел". Runs social.py health for the brand and explains each stuck post, failed post and disconnected channel with what to do.
- `plan-month` — Use when a brand that uses social-ops needs its monthly social media plan - "plan next month's posts", "make the content plan for December", "what should we post about this month", "контент-план на месяц". Writes social/plan/YYYY-MM.md from brand.md, the product's recent changes and the site, without repeating earlier months, and waits for the person's approval.
- `setup-brand` — Use when a product starts organic social posting through social-ops and Postiz, or its brand voice or channels change - "set up social posting for my product", "connect my brand to Postiz", "write the brand voice for our posts", "which channels may this brand post to", "настрой соцсети для проекта". Creates social/ in the product's project, interviews the product (site, code, docs) into brand.md and binds the brand's Postiz channels in channels.json.
- `week-drafts` — Use when the posts of a week have to be written for a brand that uses social-ops - "draft this week's posts", "write next week's social posts", "prepare the drafts for W51", "подготовь посты на неделю". Writes social/drafts/YYYY-Www.json and a readable .md twin from the approved monthly plan, with a separate text per network and pictures in social/media/, then checks it with a dry run. Never schedules anything.

## Not carried over

- hooks — Devin plugins do not support hooks
- MCP servers — Devin plugins do not support MCP server declarations

## Source

Canonical: https://github.com/agents-store/claude-public-plugins/tree/main/plugins/social-ops
