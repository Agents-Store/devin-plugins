---
name: examples
description: This skill should be used when the user asks "how do I set up social posting for my product", "connect my brand to Postiz", "draft this week's posts", "approve the posts", "why was the post not published", "check social health", or wants an end-to-end walkthrough of the social-ops plugin.
---

# social-ops Scenario Walkthroughs

Names are placeholders: the product `acme`, its site `https://acme.example`, Postiz at `https://postiz.example.com`.

## 1. Connect a brand

1. Keys: `POSTIZ_URL` and `POSTIZ_API_KEY` in the project's `.env` (or `social/.env`, gitignored).
2. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py" doctor` — both keys present, Postiz answers.
3. Run the `setup-brand` skill: it creates `social/`, interviews the product (site, code, docs) and writes `brand.md`.
4. In Postiz the channels of the brand sit in one customer named after the brand (`acme`).
5. `social.py channels --customer acme` shows them; with `--yes` it writes `social/channels.json`.
   Check: `channels.json` lists only `acme`'s channels.

## 2. A week of drafts

1. `plan-month` once a month: `social/plan/YYYY-MM.md`, approved by the person.
2. `week-drafts`: `social/drafts/YYYY-Www.json` plus `.md`, pictures in `social/media/YYYY-Www/`.
3. It ends with a dry run: `social.py schedule social/drafts/YYYY-Www.json` prints what would be scheduled and why a
   draft would be refused (a date in the past, no picture for Instagram, a channel of another brand).
   Check: Postiz shows no new post.

## 3. Approve the week

1. The person reads the `.md`, asks for changes; `approve` edits the JSON and marks refused drafts `rejected`.
2. `approve` runs `social.py schedule <file> --yes`. The guard asks once; the person says yes.
3. Check: every approved draft is `scheduled` with a `postizId`; Postiz shows them in its calendar.
   Running it again schedules nothing twice.

## 4. Something did not publish

1. `social.py health` lists stuck posts (time passed, still queued), failed posts and disconnected channels.
2. A disconnected channel: delete it in Postiz and add it again (reconnecting in place is unreliable), then
   `social.py channels --customer <brand> --yes`.
