---
name: approve
description: Use when the person reviews the drafted social posts of a brand and wants them scheduled - "show me the drafts", "approve the posts", "schedule the posts of this week", "change the second post and publish the rest", "покажи черновики", "одобряю посты". Shows the dry run of the week, applies the person's edits, marks refused posts, then schedules exactly the texts shown, behind the guard's question.
---

# Approve a week

`SOCIAL` means `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"`. Only a person approves: this skill is never
run in a scheduled run (the guard denies scheduling there).

1. Run the dry run `SOCIAL schedule social/drafts/YYYY-Www.json` and show its output to the person as it is:
   every text, date, network and picture (pictures as files the person can open). What is approved is this output,
   read from the JSON; the `.md` twin is only a reading aid. Ask what to change.
2. Apply each change to the JSON (and to the `.md`). A post the person does not want gets `"status": "rejected"`;
   it stays in the file and is never sent.
3. After any change run the dry run again, fix every refusal with the person, and show the new output in full. It
   ends with an approval code over everything that would be sent.
4. On the person's yes, run `SOCIAL schedule social/drafts/YYYY-Www.json --yes --expect <code>` with the code of the
   output the person read, as one plain command. The guard asks once, naming the brand, the week, the number of
   posts and the code. If the week changed since that dry run, social.py refuses: go back to step 3.
5. Report: scheduled, already scheduled, refused (with the reason). Each scheduled post has `status: scheduled` and
   a `postizId`. A post left `sending` got no clear answer from Postiz: the next run looks for it in the Postiz
   calendar and never sends it twice; if Postiz has no such post, the person checks the calendar and only on their
   word does it go back to `draft`. Commit the week file.

A post that must change after it is scheduled is changed in Postiz itself (the dashboard), by the person.
