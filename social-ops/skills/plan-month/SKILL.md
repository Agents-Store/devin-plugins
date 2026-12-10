---
name: plan-month
description: Use when a brand that uses social-ops needs its monthly social media plan - "plan next month's posts", "make the content plan for December", "what should we post about this month", "контент-план на месяц". Writes social/plan/YYYY-MM.md from brand.md, the product's recent changes and the site, without repeating earlier months, and waits for the person's approval.
---

# Plan a month

Needs `social/brand.md` (the `setup-brand` skill). Nothing here talks to Postiz.

## Sources, in this order

1. `social/brand.md`: voice, topics, never-list, cadence.
2. What changed in the product: `git -C <project path from brand.md> log --since=30.days --oneline`, release
   notes, the changelog, new pages on the site.
3. The last two plans in `social/plan/` and the reports in `social/reports/`: no topic or angle is repeated, and
   what did well is used again in a new form.

## The plan file

`social/plan/YYYY-MM.md`, one section per ISO week of the month (`## 2026-W51`), each with:

- the week's theme in one line;
- as many post ideas as the cadence asks, each with the network (facebook, instagram, x), the angle, the link it
  points to (a real page of the site) and the picture it needs (a product screenshot or a generated image);
- the facts each idea rests on, with their source (a commit, a page), so the week's drafts do not invent anything.

## Approval

Show the plan and ask for changes. When the person approves, add a first line `Approved: YYYY-MM-DD` and commit the
file. The `week-drafts` skill drafts only from an approved plan.
