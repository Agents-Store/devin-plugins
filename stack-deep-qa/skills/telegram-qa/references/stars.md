# Telegram Stars: synthetic payment cases

Telegram Stars (`currency: "XTR"`, an empty provider token) are tested **without any payment and without any server**. The two cases `stars-precheckout` and `stars-successful-payment` feed
synthetic `pre_checkout_query` and `successful_payment` updates to the project's bot in process (`frameworks.md` names the seam of each framework) and read back what the bot did. A Stars update is
never sent to a server: a generated Stars test opens no connection (the generator refuses a template that does), and the real Telegram test environment is used only by the live check. Never run a
Stars flow against a production bot from the public core.

## The flow, as Telegram documents it

`sendInvoice` with `currency: "XTR"`, then an update with a `pre_checkout_query`, answered by `answerPreCheckoutQuery(id, ok)` **within 10 seconds**, then a message with `successful_payment`.
"You must always check that you received a successful_payment update before delivering the goods": answering the query guarantees nothing. The bot keeps `telegram_payment_charge_id` and refunds with
`refundStarPayment(user_id, telegram_payment_charge_id)`. A bot that sells digital goods must answer `/paysupport`.

## The seven behaviours (one test each; the id is the oracle `tg_results.py` reads)

| # | Test id and oracle | Case | What it does and asserts |
|---|---|---|---|
| 1 | `stars-answers-in-time` | `stars-precheckout` | feeds a `pre_checkout_query` that matches the bot's own invoice: exactly one `answerPreCheckoutQuery`, for that query id, `ok: true`, inside 10 seconds |
| 2 | `stars-rejects-mismatch` | `stars-precheckout` | one query with another `invoice_payload`, one with another `total_amount`: each answered `ok: false` |
| 3 | `stars-delivers-only-on-payment` | `stars-successful-payment` | the pre-checkout query alone delivers nothing, the `successful_payment` does |
| 4 | `stars-idempotent-charge` | `stars-successful-payment` | the same `telegram_payment_charge_id` twice: with a `delivery_marker` the second feed must hold no delivery; without one it must hold no call with the method and `chat_id` of a delivery of the first (a fresh key or order number in the text cannot hide a repeat) |
| 5 | `stars-refund-pair` | `stars-successful-payment` | after a payment, the refund text (`refund_text`, default `/refund`; null skips the test) makes the bot call `refundStarPayment` with the paying user and the stored charge id |
| 6 | `stars-foreign-payer` | `stars-successful-payment` | a `successful_payment` from another user is not delivered to that user |
| 7 | `stars-paysupport` | `stars-successful-payment` | `/paysupport` is answered |

**Where the invoice comes from.** The tests send `buy_text` (default `/buy`) and read the `sendInvoice` call the bot makes: its `payload` and the sum of its `prices`. A bot with a fixed product gives
`payload` and `amount` in the values file instead. A bot that sends no invoice, or one that is not in `XTR`, is a contract problem (`QA-CONTRACT:`), never a finding.

**Delivery.** With no `delivery_marker`, any `send*` call except `sendChatAction` counts as a delivery: a bot that answers a refused payment politely then fails behaviour 6. The result is a heuristic:
the failure text of the three delivery checks (behaviours 3, 4 and 6) ends with "(no delivery_marker: any send counts as a delivery)", and `values.delivery_marker: null` in the result says so too. Give `delivery_marker` (text that only the delivery message holds) for an exact result.

**The synthetic updates** are fixed shapes in the templates; the user, chat, payload, amount and charge id are literals of the values file, and every charge id of a test is the `charge_id` plus a counter, so
two tests never share one.

## Not covered here

How a real test account gets a Stars balance, `sendInvoice` in XTR and `refundStarPayment` on the Telegram test environment are UNVERIFIED and parked with the test-DC class (the test DCs are closed to new accounts); a driver bound to `~~tg-user` can settle them as an opt-in check. Subscription
payments (`subscription_period`, `Update.subscription`) are not generated.
