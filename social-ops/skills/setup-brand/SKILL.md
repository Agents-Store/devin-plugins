---
name: setup-brand
description: Use when a product starts organic social posting through social-ops and Postiz, or its brand voice or channels change - "set up social posting for my product", "connect my brand to Postiz", "write the brand voice for our posts", "which channels may this brand post to", "настрой соцсети для проекта". Creates social/ in the product's project, interviews the product (site, code, docs) into brand.md and binds the brand's Postiz channels in channels.json.
---

# Set up a brand

Run in the product's own project, or point every command at its folder with `--dir <project>/social`.
`SOCIAL` below means `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"`.

## 1. Workspace and keys

1. `SOCIAL init` creates `social/` (brand.md, channels.json, plan/, drafts/, reports/, media/, a `.gitignore` that
   keeps `social/.env` out of git). It never overwrites a file that exists.
2. `POSTIZ_URL` (https) and `POSTIZ_API_KEY` must come from the same place: the project's `.env`, `social/.env` or
   the environment. Never print the key and never write it into a committed file.
3. `SOCIAL doctor` must print two `ok` lines. A `FAIL` names the missing key or the Postiz error; fix it first.

## 2. Interview the product into brand.md

Read before asking: the product's site (home, pricing, about, changelog), the project's README and docs, and
`git -C <project> log --since=60.days --oneline`. Then fill brand.md and show it to the person:

- **Product:** project path, site URL, the language of the posts, who it is for.
- **Voice:** three to five traits, each with one sentence that sounds right and one that does not.
- **Topics:** five to eight recurring themes taken from what the product really does.
- **Never:** claims the site does not back, prices or dates not on the site, competitors by name, customers'
  names or data, anything that reads as an advertisement promise.
- **Cadence:** posts per week per network (the ops project's `brands.json` holds the default).

Ask only what the sources do not answer. Write brand.md after the person agrees.

## 3. Channels

In Postiz every brand has its own group (customer) named after the brand's slug, holding its Facebook page,
Instagram account and X account. One Postiz organization serves every brand, so channels.json is the boundary: posts may go only
to the channels listed there.

1. `SOCIAL channels --customer <slug>` lists the group's channels (dry run).
2. Check the list with the person, then `SOCIAL channels --customer <slug> --yes`. The guard hook asks the person,
   because this file decides where posts may go.
3. A channel the group does not have yet is connected in Postiz first (Add channel, inside the group).

## 4. Picture library

Put 6 to 12 reusable pictures in `social/media/library/` (png, jpg, gif or webp): screenshots of the product's main
screens (taken in this session with a browser tool when one is available), the logo, the site's preview image from
the product's repository. No personal data, no customer names, no other company's marks. The scheduled weekly run
has no browser and no image generator, so its Instagram drafts take their pictures from this library.

## 5. Finish

Commit `social/brand.md`, `social/channels.json` and `social/media/library/` in the product's repository.
`social/.env` stays out of git.
Next step: the `plan-month` skill.
