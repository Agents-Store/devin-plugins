# How to get LinkedIn Ads access

How to get LinkedIn access for a user who has never used the LinkedIn Marketing API. LinkedIn has no official MCP server and no key to paste: the toolkit's `linkedin ...` commands, after a developer app is approved and signed in, are the only route. Facts read from LinkedIn's official documentation and help center on 2026-11-29; what LinkedIn does not state is marked UNCONFIRMED.

## Contents

- Which route
- Steps
- What you need (variables)
- Find the ids
- Verify
- The test ad account
- Before launch
- First-day errors

## Which route

| Need | Route |
|---|---|
| Interactive work in Claude Code | none: LinkedIn offers no MCP server for ads |
| Toolkit commands `linkedin get`, `linkedin post`, `linkedin report`, uploads, `launch` plans | the developer app and the sign-in below |

The app needs LinkedIn's approval of the Advertising API product. LinkedIn gives no official review time; reports range from days to about three weeks. Start the application first and do the rest of the setup while it waits. The approval is for ads management and reporting only, and for the owner's own real profile: LinkedIn forbids fake or shared profiles managing ad accounts, and an agency profile managing many customers' accounts is not an accepted use case.

## Steps

| Step | Do | Wait |
|---|---|---|
| 1 | Create a LinkedIn Company Page, as its Super admin | minutes |
| 2 | Create the ad account in Campaign Manager and add the payment method | minutes |
| 3 | Create the developer app | minutes |
| 4 | Verify the app: the Page's Super admin approves a link | up to 30 days to approve; usually same day |
| 5 | Register the redirect URL | minutes |
| 6 | Request the Advertising API product | days to about three weeks, no official figure |
| 7 | After approval, add the ad account to the app | minutes |
| 8 | Sign in with the toolkit | minutes |

1. **Company Page.** `https://www.linkedin.com/company/setup/new/`: create a Page for the business (not a test or fake Page: the review checks the Page's website and domain). The creator is its Super admin; more admins are added under Admin tools, Manage admins. The Page owns the app, the images and the sponsored posts, and an ad account links to exactly one Page for good.
2. **Ad account.** Open `https://www.linkedin.com/campaignmanager/accounts`, choose Create account, enter the account name, the currency (fixed for the life of the account: it must be `project.currency` in `ads/config.json`) and the Company Page, and create it. Then, in the ad account: Billing, tab Billing setup, Add payment details, fill in the card and the business name and address, Save and continue. A temporary card hold may take 5 to 7 business days to clear. Copy the nine-digit account id from the address bar. The member who will sign in needs the role Campaign manager or higher on the account (Gear icon, Manage access).
3. **Developer app.** `https://www.linkedin.com/developers/apps/new`, Create app. Fields: App name (it must not contain "LinkedIn" or "Microsoft", or the review rejects it as "Invalid App Name"), LinkedIn Page (the Page of step 1), Privacy policy URL (a real page of the business), App logo (a square image), and the legal agreement. Create app.
4. **Verify.** In the app, tab Settings, Verify, Generate URL, Copy URL, and send the URL to the Page's Super admin; they open it and approve. Then I'm done. The link works for 30 days; a denial voids every link.
5. **Redirect URL.** In the app, tab Auth, Authorized redirect URLs for your app, Add redirect URL: an https page of the owner's own site, for example `https://www.example.com/linkedin-callback`; the page does not have to exist. After the consent screen the browser ends on that address with `code=...` appended, and the toolkit needs only that code. LinkedIn documents the URL as https; whether `http://localhost` is accepted is UNCONFIRMED. Put the same value in `LINKEDIN_REDIRECT_URI`, character for character: `https://www.example.com` registered and `https://www.example.com/` sent fails with "The redirect_uri does not match the registered value" (seen on 2026-12-01). Without the variable the toolkit uses `https://example.com/`, which works only when that exact URL is registered.
6. **Advertising API.** In the app, tab Products, Advertising API, Request access, and fill in the Access Request Form (reopen it under Products, View Access Form). The exact questions are behind the login, UNCONFIRMED. Give a specific use case that is ads management or reporting. Template with a fictional company:

   > Example Outdoor Ltd (example.com) sells hiking gear to businesses. We use the Marketing API to create and manage our own LinkedIn Sponsored Content campaigns and to read their reporting for our own ad account. A reviewed script creates campaigns as drafts, a person approves each launch, and the script reads daily performance for an internal report. No member data is stored or resold, and we do not manage other companies' accounts.

   The Products tab shows the stage (Access Form Review, Identity Vetting, App Review) and, after a refusal, the reason. Complete the vetting survey within 21 days (reported by a third party, UNCONFIRMED), or the request is marked incomplete. A refusal for missing information can be re-applied for on the same tab; other refusals need a new app. Reasons LinkedIn lists: incomplete form, unapproved use case, failed e-mail or organization verification, invalid website, Page or privacy policy, invalid screencast, invalid app name, data-restriction violations.
7. **Add the ad account.** After approval: Products tab, Advertising API, View Ad Accounts (some pages call it View settings), Add Ad Account, paste the nine-digit id, save. Add the test ad account (section "The test ad account") the same way once it exists: without it every create there answers 403 "Your application is not configured to access the related advertiser account(s)" (seen on 2026-12-01). A Development-tier app edits up to 5 ad accounts and reads any; the Standard tier (a support ticket with a video of the tool at work, up to 30 business days) lifts the limit and is not needed for one's own account.
8. **Sign in.** Put `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET` (the Auth tab), `LINKEDIN_AD_ACCOUNT_ID` and, for images and posts, `LINKEDIN_ORGANIZATION_ID` into `ads/.env`, then:

```bash
python3 ads/tools/ads.py linkedin login
```

It prints the consent link with the scopes `rw_ads r_ads r_ads_reporting w_organization_social`. Open it signed in as the member who has the role of step 2, allow access, and copy the whole address the browser ends on (the page itself may be a plain example page or fail to load: that is expected). Then:

```bash
python3 ads/tools/ads.py linkedin login --redirect-url 'PASTED_ADDRESS'
```

The code in the address works once and for 30 minutes. The command stores `LINKEDIN_ACCESS_TOKEN`, its expiry date `LINKEDIN_TOKEN_EXPIRES` (60 days ahead) and, when LinkedIn issues one, `LINKEDIN_REFRESH_TOKEN`. A Development-tier app got one on 2026-12-01 (LinkedIn documents them for approved partners). With one, the toolkit renews the access token by itself; without one, run `linkedin login` again before the date it printed, and `doctor --live --only linkedin` warns in the last 7 days. While the member is still signed in to linkedin.com and the token has not expired, the consent screen is skipped. A change of scopes makes LinkedIn ask for consent again. Never paste the client secret or a token into chat, logs or URLs.

## What you need (variables)

| Item | Variable | Where it comes from |
|---|---|---|
| Client id, client secret | `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | developer app, tab Auth |
| Access token | `LINKEDIN_ACCESS_TOKEN` | `linkedin login --redirect-url ...` |
| Ad account id | `LINKEDIN_AD_ACCOUNT_ID` | Campaign Manager: the nine digits in the address, or `linkedin get adAccounts -p q=search` |
| Refresh token, expiry date | `LINKEDIN_REFRESH_TOKEN`, `LINKEDIN_TOKEN_EXPIRES` | written by `linkedin login`; the refresh token only when issued |
| Company Page id | `LINKEDIN_ORGANIZATION_ID` | the digits in the Page's admin address, or `reference` of `linkedin get adAccounts/{account}` (`urn:li:organization:<ID>`, the Page the ad account belongs to; read live on 2026-12-01); needed for image uploads, posts and the test ad account |
| Redirect URL | `LINKEDIN_REDIRECT_URI` | the value registered in step 5 |

## Find the ids

| Id | How |
|---|---|
| Ad account | `linkedin get adAccounts -p q=search`: lists the ad accounts the signed-in member can see (`id`, `name`, `currency`, `status`); it answered on 2026-12-01; the digits in the Campaign Manager address are the other source |
| Company Page | the digits in the address of the Page's admin view; they go into `urn:li:organization:<ID>` |
| Roles on the ad account | `linkedin get adAccountUsers -p q=accounts -p 'accounts=List(urn%3Ali%3AsponsoredAccount%3A<ACCOUNT_ID>)'` (UNCONFIRMED query shape) |

## Verify

```bash
python3 ads/tools/ads.py doctor --live --only linkedin
python3 ads/tools/ads.py linkedin get adAccounts/{account}
```

The first makes one read-only call and prints where to get a missing key. The second returns the name, currency, status and `servingStatuses` of the ad account; `{account}` is filled from `LINKEDIN_AD_ACCOUNT_ID`. `RUNNABLE` in `servingStatuses` means nothing holds the account back; a billing hold names itself.

## The test ad account

An app may create one test ad account, and only through the API:

```bash
python3 ads/tools/ads.py linkedin create-test-account --name 'Demo test account' --currency USD
python3 ads/tools/ads.py linkedin create-test-account --name 'Demo test account' --currency USD --yes
```

The first command shows the request, the second sends it (it needs `LINKEDIN_ORGANIZATION_ID`). The test account never serves, is never billed, has no analytics data and cannot be turned into a real one; campaigns in it cannot be copied to a real account. Put its id into `LINKEDIN_AD_ACCOUNT_ID` and add it to the app (step 7) to try a whole `launch plan`, `apply`, `status`, `diagnose` and `rollback --remove` cycle at no cost. A real ad account is always created in Campaign Manager.

## Before launch

- **Everything is a draft.** The toolkit creates every campaign group, campaign and creative as `DRAFT`, LinkedIn's "not eligible for serving" state, and switches it on only after the user's yes. Some validation waits until activation.
- **Token date.** The access token lasts 60 days. Check `doctor --live --only linkedin` before a launch.
- **Currency.** Fixed per ad account; `project.currency` in `ads/config.json` must match, or the dry run blocks the plan.
- **Version.** LinkedIn's API version is a month (`202611`); each stays supported for at least a year. Marketing version 202601 ends on 2027-01-15. The toolkit's value is `api.linkedin` in `ads/config.json`.
- **Tracking.** Conversions need the LinkedIn Insight Tag on the site and conversion rules in Campaign Manager; the toolkit does not create them.
- **Whether a draft can be created before billing is set up** is UNCONFIRMED; switching on needs a payment method.

## First-day errors

Docs: `https://learn.microsoft.com/en-us/linkedin/marketing/getting-started`

| Message or symptom | Meaning | Fix |
|---|---|---|
| Advertising API product shows "Access Form Review" for days | normal: the review has no published time | wait; answer any e-mail from LinkedIn within its deadline |
| Request refused, reason on the Products tab | see the reasons in step 6 | fix the reason and re-apply, or create a new app |
| consent screen error `redirect_uri` does not match | the redirect URL differs from the registered one | make `LINKEDIN_REDIRECT_URI` equal the Auth tab value, character for character |
| `unauthorized_scope_error` or a missing scope | the product is not approved, or a scope was not requested | wait for the approval; run `linkedin login` again |
| HTTP 401 on any call | token invalid, expired or revoked | `linkedin login` again |
| HTTP 403 `ACCESS_DENIED` | no Advertising API access, no role on the ad account, or the ad account is not added to the app | steps 2 and 7 |
| HTTP 403 "Your application is not configured to access the related advertiser account(s)" | the ad account, often the test one, is not added to the app | step 7 |
| "The redirect_uri does not match the registered value" at sign-in | `LINKEDIN_REDIRECT_URI` differs from the registered URL, often by a trailing `/` | step 5 |
| `the code was not accepted` | the code was used, or is older than 30 minutes | `linkedin login` again, use the fresh address |
| HTTP 426 | the API version is no longer supported (UNCONFIRMED code) | raise `api.linkedin` in `ads/config.json` |
| HTTP 429 | throttled | wait; do not loop |
