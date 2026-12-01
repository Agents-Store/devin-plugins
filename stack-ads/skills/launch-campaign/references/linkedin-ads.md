# LinkedIn Ads: launch reference

How to create LinkedIn campaigns with real money: the flow, the rules that make a request valid, a copy-ready plan file and look-ups, and the errors to expect. Facts were read from LinkedIn's official Marketing API documentation (Microsoft Learn, versions 2026-10 and 2026-11) and the LinkedIn help center on 2026-11-29. No body here was run against a live ad account, and LinkedIn offers no validate-only mode, so `launch apply` into DRAFT objects is the test; what the pages leave open is marked UNCONFIRMED. All calls use `python3 ads/tools/ads.py` as described in the toolkit reference of the `init-project` skill (`../../init-project/references/toolkit.md`).

## Contents

- 1. Route and flow
- 2. Before you build the plan
- 3. Plan: single image ad for website visits
- 4. Look-ups
- 5. Dry run, apply, verify, activate
- 6. Single commands
- 7. Limits and errors
- 8. Official documentation

## 1. Route and flow

There is one route: the toolkit's direct API calls (`linkedin ...`, `launch ...`). LinkedIn publishes no official MCP server and no command-line tool for ads (a vendor page of 2026-07-13 says the same); community servers exist, need the same Advertising API approval, and have no dry run on record, ledger or budget ceiling, so this plugin does not configure one. Sign-in is a 3-legged OAuth through `linkedin login`; the keys guide is `../../init-project/references/keys-linkedin.md`.

The objects, parents first:

| Level | REST collection | Ledger type | Born as | Switched on with |
|---|---|---|---|---|
| Campaign group | `adAccounts/{account}/adCampaignGroups` | `campaignGroup` | `"status": "DRAFT"` | `status` `ACTIVE` |
| Campaign | `adAccounts/{account}/adCampaigns` | `campaign` | `"status": "DRAFT"` | `status` `ACTIVE` |
| Post (a dark post, no feed shows it) | `posts` | `post` | `lifecycleState` `PUBLISHED`, `feedDistribution` `NONE` | nothing: it serves only through a creative |
| Creative | `adAccounts/{account}/creatives` | `creative` | `"intendedStatus": "DRAFT"` | `intendedStatus` `ACTIVE` |

An image first goes through `linkedin.upload_image` (registered for the Company Page, then the bytes are sent to the address LinkedIn returns). DRAFT is LinkedIn's "not eligible for serving" state: some validation is postponed until the object is switched on, so a draft that applies cleanly can still be refused at activation (audience too small, a field the draft allowed to stay empty). The toolkit refuses to create anything that is not a draft and to post anything that is not a dark post.

Flow, by campaign objective (`objectiveType`):

| Objective | In this reference | Note |
|---|---|---|
| `WEBSITE_VISIT` | yes, section 3 | single image, cost per thousand impressions or per click |
| `BRAND_AWARENESS`, `ENGAGEMENT`, `VIDEO_VIEW` | same bodies, other `objectiveType` and `costType` | video needs the video upload route, which the toolkit does not wrap: UNCONFIRMED how to send it |
| `LEAD_GENERATION` | no | needs a Lead Gen Form on the creative (`leadgenCallToAction`) |
| `WEBSITE_CONVERSIONS` | no | needs conversions defined in Campaign Manager and the Insight Tag on the site |
| `JOB_APPLICANTS` | no | job ads need Talent Solutions |

Spelling: the field table of LinkedIn's campaigns page lists `WEBSITE_VISITS` and `VIDEO_VIEWS`, but the API refuses them (422 "is not an enum symbol", 2026-12-01); the combinations page and the API use `WEBSITE_VISIT` and `VIDEO_VIEW`. The toolkit refuses the plural forms before the call.

Campaign `type` here is `SPONSORED_UPDATES` (Sponsored Content, shown in the feed). Others are `TEXT_AD`, `SPONSORED_INMAILS`, `DYNAMIC` and event ads; `CONTENT` is for managed accounts only.

## 2. Before you build the plan

| Check | Rule |
|---|---|
| API version | The toolkit sends `LinkedIn-Version` from `api.linkedin` in `ads/config.json` (`202611` by default). LinkedIn supports each monthly version for at least a year; Marketing version 202601 ends on 2027-01-15. A missing or sunset version is an error (HTTP 426 on a sunset version: UNCONFIRMED code) |
| Sign-in | The access token lasts 60 days. `linkedin login` stores it with its expiry date, and the refresh token when LinkedIn issues one (a Development-tier app got one on 2026-12-01). Without one, run `linkedin login` again before the date it printed; the toolkit stops with that message once the date has passed |
| App access | The app must have the Advertising API product, and the ad account must be added to it: developer portal, Products tab, View Ad Accounts. The Development tier lets an app read any ad account and edit up to 5; the Standard tier removes the limit |
| Roles | The member who signed in needs `CAMPAIGN_MANAGER` or higher on the ad account (`CREATIVE_MANAGER` cannot create campaigns, `VIEWER` only reads), and `ADMINISTRATOR` or `DIRECT_SPONSORED_CONTENT_POSTER` on the Company Page to post |
| Account | `LINKEDIN_AD_ACCOUNT_ID` is the ad account; write `{account}` in a path, `{account_urn}` where a body names the account, `{organization_urn}` for the Company Page. A path or body that names another ad account is refused. `linkedin get adAccounts/{account}` returns `name`, `currency`, `status`, `servingStatuses`, `test` |
| Currency | A budget is `{"amount": "20.00", "currencyCode": "USD"}`: whole currency units as text, the currency of the ad account (fixed per account). The toolkit refuses a different `currencyCode` than `project.currency` (or `project.currencies.linkedin`) in `ads/config.json`; it never divides by 100, also for yen and the like |
| Budget ceiling | A `dailyBudget` above `guardrails.max_daily_budget` is refused, for one object and for the sum of a plan. A `totalBudget` (lifetime) on a campaign or a group is refused until the user sets `guardrails.max_total_budget`. A group `totalBudget` caps its campaigns' totals; a group needs a `runSchedule` end when it has one |
| Test account | An app may create one test ad account (`linkedin create-test-account --yes`): it never serves, is never billed and has no analytics data. Use it for the first full run |
| Ids | A create answers with an empty body and the new id in the `x-restli-id` header (`x-linkedin-id` is read as well). `{{step.id}}` is a number for a group and a campaign, a URN for a post and a creative; the plan writes the URN around it (`urn:li:sponsoredCampaign:{{campaign.id}}`) |

## 3. Plan: single image ad for website visits

Save as `ads/launch/linkedin-visits.json`. Replace the texts, the file and the targeting ids (section 4). This plan ran on a test ad account on 2026-12-01 (upload, group, campaign, post, creative, all drafts; status, diagnose, removal) after two corrections now in it: `WEBSITE_VISIT`, and no `dscAdType`. Times are milliseconds since 1970 (UTC): 1796601600000 is 2026-12-07 00:00 and 1797206400000 is 2026-12-14 00:00. Paths in `file` are relative to the project root.

```json
{
  "name": "linkedin-visits-demo",
  "platform": "linkedin",
  "objective": "Website visits from marketing managers in the United States",
  "budget": {"daily": 20, "currency": "USD"},
  "landing_url": "https://example.com/",
  "steps": [
    {"id": "image", "do": "linkedin.upload_image",
     "with": {"file": "ads/creatives/hero-1200x1200.png"}},
    {"id": "group", "do": "linkedin.post",
     "with": {"path": "adAccounts/{account}/adCampaignGroups", "body": {
       "account": "{account_urn}",
       "name": "Demo group",
       "status": "DRAFT",
       "runSchedule": {"start": 1796601600000, "end": 1797206400000}}}},
    {"id": "campaign", "do": "linkedin.post",
     "with": {"path": "adAccounts/{account}/adCampaigns", "body": {
       "account": "{account_urn}",
       "campaignGroup": "urn:li:sponsoredCampaignGroup:{{group.id}}",
       "name": "Demo website visits",
       "status": "DRAFT",
       "type": "SPONSORED_UPDATES",
       "objectiveType": "WEBSITE_VISIT",
       "costType": "CPM",
       "unitCost": {"amount": "30.00", "currencyCode": "USD"},
       "dailyBudget": {"amount": "20.00", "currencyCode": "USD"},
       "locale": {"country": "US", "language": "en"},
       "offsiteDeliveryEnabled": false,
       "politicalIntent": "NOT_POLITICAL",
       "runSchedule": {"start": 1796601600000, "end": 1797206400000},
       "targetingCriteria": {"include": {"and": [
         {"or": {"urn:li:adTargetingFacet:locations": ["urn:li:geo:103644278"]}},
         {"or": {"urn:li:adTargetingFacet:jobFunctions": ["urn:li:function:<FUNCTION_ID>"]}}]}}}}},
    {"id": "post", "do": "linkedin.post",
     "with": {"path": "posts", "body": {
       "author": "{organization_urn}",
       "adContext": {"dscAdAccount": "{account_urn}", "dscStatus": "ACTIVE"},
       "commentary": "Your introductory text, up to 150 characters",
       "visibility": "PUBLIC",
       "distribution": {"feedDistribution": "NONE", "thirdPartyDistributionChannels": []},
       "content": {"media": {"id": "{{image.image}}"}},
       "contentLandingPage": "https://example.com/",
       "contentCallToActionLabel": "LEARN_MORE",
       "lifecycleState": "PUBLISHED",
       "isReshareDisabledByAuthor": true}}},
    {"id": "creative", "do": "linkedin.post",
     "with": {"path": "adAccounts/{account}/creatives", "body": {
       "campaign": "urn:li:sponsoredCampaign:{{campaign.id}}",
       "content": {"reference": "{{post.id}}"},
       "intendedStatus": "DRAFT"}}}
  ]
}
```

Fields used:

| Field | Level | Required | Allowed values | Rule |
|---|---|---|---|---|
| `account` | group, campaign | yes | `{account_urn}` | the ad account the object belongs to |
| `status` | group, campaign | yes (toolkit) | `DRAFT` at creation | other values: `ACTIVE`, `PAUSED`, `ARCHIVED`, `COMPLETED`, `CANCELED`, `PENDING_DELETION`, `REMOVED`. Whether `PAUSED` is accepted at creation is UNCONFIRMED: the toolkit uses `DRAFT` |
| `runSchedule` | group (start required), campaign | start yes | `start`, `end` in milliseconds | a group's end is required when it carries a `totalBudget` |
| `campaignGroup` | campaign | yes | the group URN | `urn:li:sponsoredCampaignGroup:{{group.id}}` |
| `type`, `objectiveType` | campaign | yes | section 1 | `objectiveType` cannot be changed later |
| `costType`, `unitCost` | campaign | yes | `CPM`, `CPC`, `CPV`; amount and currency | the bid; the amount must stay within the limits of `adBudgetPricing` (section 4), and at or below a `totalBudget` (section 7) |
| `dailyBudget` | campaign | one of the two | budget object | the toolkit checks it against the ceiling and the plan's `budget.daily` |
| `locale` | campaign | yes | `country`, `language` | the language of the ad |
| `offsiteDeliveryEnabled` | campaign | yes | `true` or `false` | `false` keeps delivery on LinkedIn only (no Audience Network) |
| `politicalIntent` | campaign | yes | `POLITICAL`, `NOT_POLITICAL`, `NOT_DECLARED` | a legal statement of the advertiser: ask the user, never fill it in from a sample |
| `targetingCriteria` | campaign | yes | facets in `include`, optional `exclude` | facets within one `or` are alternatives, the `and` entries all must hold; at least 300 members must match (section 7) |
| `author`, `adContext` | post | yes | organization URN; `dscAdAccount`, `dscStatus` | `dscStatus` `ACTIVE` means the content can be served. `dscAdType` is read-only: a create that carries it is refused (422, 2026-12-01), and the toolkit refuses it first |
| `distribution` | post | yes (toolkit) | `feedDistribution` `NONE` | otherwise the post would appear on the Company Page: refused |
| `content` (media id) | post | yes | the image URN | `{{image.image}}` from the upload step |
| `contentLandingPage`, `contentCallToActionLabel` | post | for a click-through | URL; `LEARN_MORE`, `SIGN_UP`, `DOWNLOAD`, `REGISTER`, `REQUEST_DEMO` and others | the field names are in the post schema; the label list per ad format is UNCONFIRMED: the ad specs page lists Apply, Download, View Quote, Learn More, Sign Up, Subscribe, Register, Join, Attend, Request Demo |
| `content.media.title`, `content.media.altText` | post | no | text | the headline under the image and the image description; both were accepted on 2026-12-01 |
| `commentary` | post | yes | text | the introductory text: 150 characters shown, 3,000 maximum (copy limits: `../../ad-copy/references/limits.md`) |
| `campaign`, `content.reference` | creative | yes | campaign URN; post URN | `/posts` returned `urn:li:share:...` for a dark image post (2026-12-01); the toolkit passes the id through as it came. Removing the plan deletes group, campaign and creative, not the post: the dark post stays hidden on the Page |
| `intendedStatus` | creative | yes (toolkit) | `DRAFT` at creation | values `ACTIVE`, `PAUSED`, `DRAFT`, `ARCHIVED`, `CANCELED`; the parent campaign's status wins: a creative under a paused campaign does not serve |

Rules the toolkit enforces on every step: nothing is created but a draft, a dark post and a creative of the plan's own campaign; a plan never changes or removes what exists; a body names no ad account but the one in `ads/.env`; a campaign without a budget of its own needs a group `totalBudget` (and lifetime budgets need the ceiling).

## 4. Look-ups

Read calls through `linkedin get`. A value keeps its `(`, `)`, `,` and `:` as typed, so write every URN value with `%3A` for its colons: `facet=urn:li:adTargetingFacet:jobFunctions` with raw colons was refused (400 `ILLEGAL_ARGUMENT`, 2026-12-01), the `%3A` form answered.

| Need | Call |
|---|---|
| Which facets exist | `python3 ads/tools/ads.py linkedin get adTargetingFacets` |
| Job functions, seniorities, industries, company size ranges | `python3 ads/tools/ads.py linkedin get adTargetingEntities -p q=adTargetingFacet -p queryVersion=QUERY_USES_URNS -p facet=urn%3Ali%3AadTargetingFacet%3AjobFunctions` (also `seniorities`, `industries`, `staffCountRanges`); for example Marketing is `urn:li:function:15` |
| A place (geo URN) | `python3 ads/tools/ads.py linkedin get adTargetingEntities -p q=typeahead -p queryVersion=QUERY_USES_URNS -p facet=urn%3Ali%3AadTargetingFacet%3Alocations -p query=Berlin -p 'locale=(language:en,country:US)'` |
| Job titles, skills, employers | the same `q=typeahead` call with the facet `titles`, `skills` or `employers` |
| Audience size | `audienceCounts` takes the same targeting criteria as the campaign; how a nested criteria value is passed in a query is UNCONFIRMED: read the response `message` if it is refused, or read the forecast in Campaign Manager |
| Allowed budget and bid range | `python3 ads/tools/ads.py linkedin get adBudgetPricing -p q=criteriaV2 -p 'account=urn%3Ali%3AsponsoredAccount%3A<ACCOUNT_ID>' -p bidType=CPM -p campaignType=SPONSORED_UPDATES -p matchType=EXACT -p 'targetingCriteria=(include:(and:List((or:(urn%3Ali%3AadTargetingFacet%3Alocations:List(urn%3Ali%3Ageo%3A103644278))),(or:(urn%3Ali%3AadTargetingFacet%3AjobFunctions:List(urn%3Ali%3Afunction%3A8))))))'` returns `bidLimits` (min, max), `suggestedBid` (min, default, max) and `dailyBudgetLimits` (min, default, max). This exact call answered on 2026-12-01 (US, engineering and IT: bid 2 to 300 USD, suggested CPM 66 to 252, daily budget from 10 USD) |
| Who can act on the account | `python3 ads/tools/ads.py linkedin get adAccountUsers -p q=accounts -p 'accounts=List(urn%3Ali%3AsponsoredAccount%3A<ACCOUNT_ID>)'` (UNCONFIRMED query shape) |

Targeting ids go into `targetingCriteria` as URNs, for example `urn:li:geo:...`, `urn:li:function:...`, `urn:li:seniority:...`. Put the ids you used into `ads/research/audiences.md`.

## 5. Dry run, apply, verify, activate

```bash
python3 ads/tools/ads.py launch plan --file ads/launch/linkedin-visits.json
python3 ads/tools/ads.py launch apply --file ads/launch/linkedin-visits.json --yes
python3 ads/tools/ads.py launch status --file ads/launch/linkedin-visits.json
python3 ads/tools/ads.py launch diagnose --file ads/launch/linkedin-visits.json
python3 ads/tools/ads.py launch activate --file ads/launch/linkedin-visits.json --yes
python3 ads/tools/ads.py launch rollback --file ads/launch/linkedin-visits.json --remove --yes
```

`launch plan` checks the plan file, the DRAFT statuses, the dark post, the budgets (the sum the steps carry against `budget.daily` and the ceiling), the account currency against `project.currency` and the step references, and prints the eight blocks. LinkedIn has no validate-only mode, so VALIDATE says `checked by the toolkit only` for a step and `wait` for a step that needs an id of an earlier one; nothing is uploaded or created. It cannot catch an unknown targeting URN, a budget below LinkedIn's minimum, a bid out of range, a missing role or a creative that will be rejected. Close that gap with the look-ups of section 4 and treat `launch apply` as the real validation: every object is created as a draft and the first failing step stops the run with LinkedIn's `code`, `message` and the field it names. After a failure fix that step, run `launch plan` again, show it, and after the user's yes run `launch apply`: applied steps are skipped and may not be edited. A failure without a clear answer (a timeout, an HTTP 5xx) may have created the object anyway: look for it in Campaign Manager by name, tell the user, and use `--resend STEP` only after they agreed.

Verify before activating:

| Check | How |
|---|---|
| State | `launch status --file ...` reads the group, campaign and creative back (`status`, `intendedStatus`, `servingStatuses`) |
| Review | `linkedin get adAccounts/{account}/creatives/<CREATIVE_URN_ENCODED>` returns `intendedStatus`, `isServing` and the review; the toolkit reads APPROVED and REJECTED, anything else as in review. A creative is reviewed once it is switched on; one image ad was APPROVED within about 40 minutes on 2026-12-01 |
| Audience | the campaign must reach at least 300 members, or LinkedIn does not serve it |
| Payment | drafts were created while the account read `servingStatuses` `BILLING_HOLD` (no payment method yet, 2026-12-01); serving needs a payment method (Campaign Manager, Billing, Billing setup), after which the account reads `RUNNABLE` |

Removal (`launch rollback --remove`) deletes what is still a `DRAFT` and archives what has run: a group, a campaign and a creative that had delivered and reached their total budget (`COMPLETED`) took `ARCHIVED` on 2026-12-01. The log says which one happened to each object. The dark post and the uploaded image stay on the Page; nothing serves them.

`launch activate` without `--yes` changes nothing: it prints what would be switched on and the budget of the plan. With `--yes` it starts spend, after the user's explicit yes to the daily budget stated in words. It switches the group, then the campaign, then the creative; the first refusal stops it and names the object. Delivery begins after review: read `launch diagnose` after an hour and again the next day. `launch rollback` pauses what the plan created, creative first (a draft is not paused: it does not serve already); `--remove` deletes what is still a draft and archives the rest (UNCONFIRMED: the documentation names `PENDING_DELETION` for a campaign that is not a draft; check on the test account). The dark post and the uploaded image stay in the Company Page's account: nothing serves them without a creative.

## 6. Single commands

Edits to what exists are single commands, each its own small launch: run it without `--yes`, show the output, state the daily budget in words when it can deliver, add `--yes` after the user's yes, and `--activate` as well when it switches something on.

```bash
python3 ads/tools/ads.py linkedin patch adAccounts/{account}/adCampaigns/<CAMPAIGN_ID> --data @ads/launch/pause.json
python3 ads/tools/ads.py linkedin patch adAccounts/{account}/adCampaigns/<CAMPAIGN_ID> --data @ads/launch/pause.json --yes
python3 ads/tools/ads.py linkedin delete adAccounts/{account}/adCampaigns/<CAMPAIGN_ID> --yes
```

The body file of an update is `{"patch": {"$set": {"status": "PAUSED"}}}` (a creative uses `intendedStatus`); a budget is replaced whole, `{"patch": {"$set": {"dailyBudget": {"amount": "15.00", "currencyCode": "USD"}}}}`, and the toolkit refuses a part of it such as `dailyBudget.amount`. `linkedin delete` removes drafts only. A report is `linkedin report --start 2026-12-07 --end 2026-12-13`.

## 7. Limits and errors

| Limit | Value |
|---|---|
| Daily budget minimum | 10 USD in `dailyBudgetLimits` for a US account on 2026-12-01; no fixed minimum is published and it may differ by currency and targeting: read `adBudgetPricing` |
| Lifetime budget below the bid | a campaign with `totalBudget` 10 and `unitCost` 70 was created as a draft, and switching it on failed with "totalBudget/amount value 10 cannot be lower than 70.0" (2026-12-01). The toolkit refuses that pair at plan time. A bid far under `suggestedBid` still delivered: 10 USD CPM against a suggested 66 gave about 1,000 impressions in the first hours |
| Audience | at least 300 members must match the targeting |
| Reporting | 15,000 rows and no paging per call; 45 million metric values per 5 minutes; performance data is near real time, demographic data 24 to 48 hours late |
| Application rate limits | not stated on the pages read: UNCONFIRMED; on HTTP 429 slow down |
| Development tier | edit up to 5 ad accounts, create 1 test ad account |

Errors come as JSON with `status`, `code`, `message` and, for a bad field, `errorDetails.inputErrors`; the toolkit prints them in one line:

| Status | Meaning and fix |
|---|---|
| 401 | token invalid, expired or revoked: `python3 ads/tools/ads.py linkedin login` again |
| 403 | the app lacks the product or scope for the call, the member lacks a role on the ad account or Page, or the ad account is not added to the app: check section 2 |
| 400 or 422 | a field is missing or invalid (which of the two LinkedIn sends for which error is UNCONFIRMED): the message names the field; a draft may pass what activation refuses |
| 404 | the object does not exist or belongs to another ad account; on removal the toolkit skips it |
| 426 | `LinkedIn-Version` no longer supported: raise `api.linkedin` in `ads/config.json` (UNCONFIRMED code) |
| 429 | throttled: wait, do not loop |
| 5xx | LinkedIn-side: the write may have landed, so look before sending it again |

`servingStatuses` on a campaign or the account is `RUNNABLE` when nothing holds it back; any other value names the hold (billing, schedule, budget). The full list of values is UNCONFIRMED: `launch diagnose` prints them as they come.

## 8. Official documentation

Base `https://learn.microsoft.com/en-us/linkedin/marketing/`. Pages: getting started `getting-started`, `quick-start`; access tiers `increasing-access`; versions `versioning`; restricted uses `restricted-use-cases`; OAuth `https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow` and `.../programmatic-refresh-tokens`; accounts `integrations/ads/account-structure/create-and-manage-accounts`; groups `.../create-and-manage-campaign-groups`; campaigns `.../create-and-manage-campaigns`; creatives `.../create-and-manage-creatives`; images `community-management/shares/images-api`; posts `community-management/shares/posts-api`; targeting `integrations/ads/advertising-targeting/ads-targeting`; budgets and bids `integrations/ads-reporting/ad-budget-pricing`; reporting `integrations/ads-reporting/ads-reporting`. Ad specs: `https://www.linkedin.com/help/linkedin/answer/a426534` and `https://business.linkedin.com/advertise/ads/ads-guide/single-image-ads`. Developer portal `https://www.linkedin.com/developers/apps`; Campaign Manager `https://www.linkedin.com/campaignmanager`.
