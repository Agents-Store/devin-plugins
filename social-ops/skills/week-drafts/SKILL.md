---
name: week-drafts
description: Use when the posts of a week have to be written for a brand that uses social-ops - "draft this week's posts", "write next week's social posts", "prepare the drafts for W51", "подготовь посты на неделю". Writes social/drafts/YYYY-Www.json and a readable .md twin from the approved monthly plan, with a separate text per network and pictures in social/media/, then checks it with a dry run. Never schedules anything.
---

# Draft a week

Needs an approved plan for the month (`plan-month`) and `social/channels.json` (`setup-brand`).
`SOCIAL` means `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"`. This skill never passes `--yes`: scheduling is
the `approve` skill's, after a person has read the drafts. In a scheduled run (`SOCIAL_OPS_HEADLESS=1`) it is the
same: the run ends with the drafts.

## The week file

`social/drafts/YYYY-Www.json` (ISO week, e.g. `2026-W51.json`):

```json
{
  "brand": "<slug>",
  "week": "2026-W51",
  "items": [
    {"id": "d1", "network": "instagram", "channel": "<channel id from channels.json>",
     "date": "2026-12-15T09:00:00Z", "text": "...", "images": ["media/2026-W51/d1.png"],
     "status": "draft", "postizId": null, "error": null}
  ]
}
```

- `network`: `facebook`, `instagram` or `x`; `channel`: an id from channels.json of the same network.
- `date`: UTC with `Z`, inside the week, at least 10 minutes and at most 30 days from now; spread the posts over
  the week at times the audience is awake.
- `text`: written for that network, in the brand's language and voice. Instagram: up to 2200 characters, a picture
  is required, hashtags (3 to 8) at the end, no links in the text. Facebook: a link to the page the idea points to.
  X: up to 280 characters as X counts them (a link, with or without https://, is 23, an emoji or a CJK character
  is 2), one link at most with a space or line break after it, no more than 2 hashtags; pictures optional, at
  most 4, a GIF only alone. `&` counts 5 (Postiz escapes it): write "and".
- `images`: paths inside `social/media/` only (png, jpg, gif, webp). In a scheduled run take them from
  `social/media/library/` (see `setup-brand`); with a person, new product screenshots or images from an image
  generator available in the session go to `social/media/YYYY-Www/`. No personal data, no other company's marks.
- `status` starts as `draft`; ids are `d1`, `d2`, … in date order.

## Check

1. `SOCIAL schedule social/drafts/YYYY-Www.json` (dry run) prints every post that would be scheduled, with its
   text, and why a draft is refused. Fix every refusal and run it again until nothing is refused. Its approval code
   belongs to the person who approves the week (`approve`); never use it here.
2. Write `social/drafts/YYYY-Www.md`: per post the date, network, channel name, text and pictures, as the person
   will read them.
3. Tell the person the drafts are ready and that the `approve` skill schedules them.
