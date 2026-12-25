# Telegram's terms and the guardrails of this layer

Read 2026-12-13 from the pages named below. This is the plugin's reading of the text, not legal advice.

## The terms that apply

**API Terms of Service** (the page on Telegram's API site, `api/terms`):

- 1.4: "It is forbidden to interfere with the basic functionality of Telegram. This includes but is not limited to: ... preventing self-destructing content from disappearing, preventing last seen and
  online statuses from being displayed correctly, tampering with the 'read' statuses of messages (e.g. implementing a 'ghost mode'), preventing typing statuses from being sent/displayed, etc." (The
  first item of the list, about actions on behalf of a user, is left out here because the publication gate reads its wording as an instruction; read it on the page. An account that the operator brings
  to the run through a driver bound to `~~tg-user` acts only for the operator.)
- 1.5: "Your use of the Telegram API is further subject to the Telegram Terms of Service for Content Licensing and AI Scraping. As such, you are prohibited from using, accessing or aggregating data obtained from
  the Telegram platform to train, fine-tune or otherwise engage in the development, enhancement or deployment of artificial intelligence, machine learning models and similar technologies."

**Content licensing** (`tos/content-licensing`): "Access to user-generated content for any purpose other than ordinary, legitimate, and intended use of the Telegram platform as its user is prohibited. As a
limited exception, Telegram permits access to data required to launch and operate a legitimate third-party Telegram Client, Telegram Bot, or Telegram Mini App ... licensed on a retractable, limited,
non-exclusive, non-transferable and non-sublicensable basis solely to the extent strictly required to operate the relevant service." Under "Large Language Models and AI" the text prohibits "the scraping,
indexing, harvesting, aggregation or use of data obtained from its platform to train, fine-tune, validate or otherwise engage in the development, enhancement, benchmarking or deployment of artificial
intelligence, machine learning models and similar technologies", with exceptions only on the "explicit, informed, affirmative and continued consent" of every relevant user.

**Bot Platform Developer Terms** (`tos/bot-developers`) 4.3: "You agree not to use your TPA to collect, store, aggregate or process data beyond what is essential for the operation of your services. Always
prohibited uses include any form of data collection aimed at creating large datasets, machine learning models and AI products."

## The owner's decision

The owner allowed an LLM agent to read the replies of the TEST bot during a run, under the "benchmarking" wording above, on one condition: the replies are purged after the report. The agent's reasoning
over them is part of the operator's own testing of their own bot.

## The guardrails

- Only the operator's own `api_id` (API terms 2.1). The test DCs are closed to new accounts (2026-12-17), so the public plugin makes no account; an account of a driver bound to `~~tg-user` is the operator's own, on the
  test environment unless that driver says otherwise. The plugin's own driver refuses a bot target whose environment is not the test one.
- No `save_chat_data`-style capture, no export or indexing of a chat: the plugin reads the replies of the one bot of the scope, for the length of the run.
- Message text stays in the run folder (`user/transcript.jsonl`, `user/ops/*/result.json`, and the `transcript` and `excerpt` of a transcript evidence file) and is PURGED after the report by `tg_purge.py`
  (exit 5 when a removal fails), except the evidence of a confirmed finding.
- No Telegram text in evals, prompts, datasets or fixtures that ship with the plugin; the fixtures of the tests are written by hand.
- An account of a bound `~~tg-user` driver sends only to the one bot of the confirmed scope (the plugin's own driver answers `not_in_scope` for any other chat) and at the pace of the guard; no mass send, no group or channel operation.
