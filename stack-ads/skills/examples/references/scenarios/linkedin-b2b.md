# Scenario: LinkedIn for a B2B product, first on the test ad account

The project sells Example Planner, a campaign planning tool for marketing teams at companies of 50 to 500 people, market United States. The brief, the research and an approved media plan exist: one LinkedIn campaign for website visits at 20 USD a day for a week, after Google Search. The LinkedIn developer app got the Advertising API product a week ago (the review took six days; LinkedIn gives no official figure), the ad account is added to the app, and `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET`, `LINKEDIN_AD_ACCOUNT_ID` and `LINKEDIN_ORGANIZATION_ID` are in `ads/.env`. The user says: "Get the LinkedIn campaign ready, and try it on the test account first." All ids below are invented.

## 1. Sign in and check (`init-project`)

The sign-in is two commands. The first prints the consent link; the user opens it, allows access and pastes the address the browser ends on (the page itself is a plain page of their site: expected) into the second.

```bash
python3 ads/tools/ads.py linkedin login
python3 ads/tools/ads.py linkedin login --redirect-url 'PASTED_ADDRESS'
python3 ads/tools/ads.py doctor --live --only linkedin
```

The second command prints the date the token runs out, 60 days ahead, and says that no refresh token was issued, so the sign-in is repeated before that date. The check shows the ad account name, its currency (USD, the same as `project.currency`) and `RUNNABLE`.

## 2. The test account (`launch-campaign`)

The app may own one test ad account, which never serves and is never billed. The user agrees to try the whole path there first:

```bash
python3 ads/tools/ads.py linkedin create-test-account --name 'Example test account' --currency USD
python3 ads/tools/ads.py linkedin create-test-account --name 'Example test account' --currency USD --yes
```

The first call prints the request and sends nothing; the second creates the account and prints its id. The user adds it to the app (View Ad Accounts) and swaps `LINKEDIN_AD_ACCOUNT_ID` in `ads/.env` for the run.

## 3. Targeting from the research (`market-research`)

The audience of the brief is marketing managers and directors in the United States at companies of 51 to 500 people. The facets are resolved at launch time:

```bash
python3 ads/tools/ads.py linkedin get adTargetingEntities -p q=adTargetingFacet -p queryVersion=QUERY_USES_URNS -p facet=urn%3Ali%3AadTargetingFacet%3AjobFunctions
python3 ads/tools/ads.py linkedin get adTargetingEntities -p q=adTargetingFacet -p queryVersion=QUERY_USES_URNS -p facet=urn%3Ali%3AadTargetingFacet%3Aseniorities
python3 ads/tools/ads.py linkedin get adTargetingEntities -p q=adTargetingFacet -p queryVersion=QUERY_USES_URNS -p facet=urn%3Ali%3AadTargetingFacet%3AstaffCountRanges
```

Location, job function and seniority go into the plan; company size is left out for the first run, because three facets keep the audience far above the 300-member minimum. The ids are written to `ads/research/audiences.md` with the date.

## 4. Copy and creative (`ad-copy`, `ad-creatives`)

Three introductory texts of 150 characters or less with the hook first, three headlines of 70 or less, one description, the call to action Learn More. One 1200x1200 image from the product screenshot, checked against the file rules of the specs reference: JPG or PNG, 5 MB or less. The user approves the pack.

## 5. Plan, dry run, apply (`launch-campaign`)

The plan follows the LinkedIn reference, section 3: image upload, a draft campaign group, a draft campaign (`WEBSITE_VISIT`, 20 USD a day, a one-week schedule), a dark post and a creative with `"intendedStatus": "DRAFT"`.

```bash
python3 ads/tools/ads.py launch plan --file ads/launch/us_linkedin_visits_202612.json
```

The dry run prints the eight blocks. LinkedIn has no validate mode, so the steps say `checked by the toolkit only`, and the account line reads `LinkedIn ad account` with the test account's id. The user reads it and approves the apply.

```bash
python3 ads/tools/ads.py launch apply --file ads/launch/us_linkedin_visits_202612.json --yes
python3 ads/tools/ads.py launch status --file ads/launch/us_linkedin_visits_202612.json
```

Apply creates the five objects and `status` reads DRAFT on the group, the campaign and the creative. On the test account the user then runs `launch activate --yes` after a plain statement: "this account never serves; nothing is spent". Activation of the campaign is refused with a message that the audience is too small for the schedule: a draft let it pass, and the message names the field. The user widens the job function list, the plan changes, the dry run is shown again, and the apply starts from a clean ledger after `launch rollback --remove --yes`, which deletes the drafts and archives what was switched on.

## 6. The real account

The user puts the real ad account id back into `ads/.env`, the dry run is repeated, and after the specific yes to "20 USD a day for seven days, 140 USD at most" the plan is applied and activated. The first diagnosis comes the next day:

```bash
python3 ads/tools/ads.py launch diagnose --file ads/launch/us_linkedin_visits_202612.json
python3 ads/tools/ads.py linkedin report --start 2026-12-07 --end 2026-12-08
```

It reads the status of the group, the campaign and the creative, the review of the creative, `servingStatuses`, the schedule window and the impressions since activation. Approved, on, and no impressions after six hours is a failure with suspects; sooner it says "too early". The weekly review follows (`performance-report`), with the token's expiry date in view: the sign-in is repeated before it, or the next report stops with a message.
