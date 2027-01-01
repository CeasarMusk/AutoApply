# Roadmap: autofill every posting

Goal: every posting search finds can be autofilled, not just the ones on Greenhouse / Lever / Ashby.
The SimplifyJobs GitHub lists (internships + new grad) have ~8,000 active postings. This is where they live
(counted 2026-11-23):

| Site | Active postings | Status |
|---|---|---|
| Greenhouse / Lever / Ashby | ~2,000 | Full support |
| Workday | ~2,300 | Built, not yet verified past sign-in (Phase 4) |
| iCIMS | ~700 | Best effort (parked): stops at sign-in (Phase 5) |
| SmartRecruiters / Workable / Jobvite | ~400 | Workable and Jobvite full; SmartRecruiters blocks the automated browser (Phase 3) |
| Company career sites, Oracle, Taleo, SuccessFactors, Pinpoint… | ~2,800 | Best effort (parked, Phase 6) |

Rule for every phase: **AutoApply never clicks Submit, Create Account or sign-in, and never touches bot
checks.** It may click "Apply"-type links to reach a form. Password fields are never read or saved.

---

## Phase 1: GitHub lists as a source ✅ done

- `sources/github_lists.py` reads the SimplifyJobs `listings.json` files, keeps only active, visible postings,
  and caches them for 1h in `~/.autoapply/cache/github_lists.json`.
- Greenhouse/Lever/Ashby boards linked from the lists (~750) are added to search, so those jobs come with
  full descriptions plus every other open role at those companies.
- All other listings become jobs with `source` = `workday`, `icims`, `smartrecruiters`, `workable`, `jobvite` or `web`.
- If a linked board's API fails, its GitHub listing stands in for it. Saved jobs on that board aren't closed.
- Turn it off with `set GITHUB false`.
- Result: a remote-intern search went from 65 boards to 811 boards and ~60k jobs, with 344 matches; it takes ~35s.

## Phase 2: Site adapters + generic fallback ✅ done

- `apply/sites/`: `for_job(job)` picks an adapter by source, then by URL host. Each adapter defines
  `form_url`, `prepare` (cookie banner, click "Apply"), `enrich` and `step_signature`.
- Greenhouse / Lever / Ashby are full support. Every other site uses the generic adapter (best effort).
- `runner.wait_for_user`: while the "When you're done" prompt is up, it watches for a step, URL or new-tab
  change and re-scans and fills on its own.
- Learning across pages: answers you change on any page of a multi-page form can be saved.
- Honeypot fields ("for robots only") are dropped. When a bot check shows up, the user is told to solve it.

Dry-run results: Workable filled almost completely. Workday and iCIMS reach sign-in with the email filled.
A Gusto-hosted company page stops at Cloudflare's human check.

## Phase 3: Single-page ATS adapters (SmartRecruiters, Workable, Jobvite): ✅ done (SmartRecruiters blocked by its bot check)

Adapters are in `apply/sites/__init__.py`. Full support needs 3 real runs with no failed fields. Results (2026-12-29):

- **Workable: full support.** 4 companies dry-run with no failed fields. Its styled radios and multi-select
  checkboxes are scanned and ticked. It pre-fills Address with its own guess, so check that field.
- **Jobvite: full support.** 3 companies' first pages dry-run with no failed fields, and the user ran a 3-page form
  that filled well past "Next". Some companies show a consent page first (the user accepts it).
- **SmartRecruiters: best effort, blocked.** `/apply` only shows the posting, so the adapter clicks the posting's
  button. The form is behind a DataDome bot check: headless runs are stopped, and in a normal run the site still
  answered "access is temporarily restricted" after the user solved the captcha. AutoApply doesn't work around bot
  checks, so it points the user to their normal browser. The form itself has never been seen, so filling is untested.

## Phase 4: Workday (largest share): built, needs real runs

Built 2026-12-30: `apply/accounts.py`, `apply/sites/workday.py`, `accounts` commands, tests on local pages.
A real signed-in run (Unisys, 2026-12-30) got through the bot check and reached My Experience. Its markup led to fixes
for search boxes, skills and the resume upload. The rest gets confirmed through the user's normal applications, with no
separate testing push. Left to confirm:
- Run it again to confirm those fixes, and carry on to Review: Application Questions, Voluntary Disclosures and Self
  Identify are unverified. Then 2 more employers with no failed fields → full support.
- Cloudflare blocks invisible (dry-run) browsers, so test with a visible one.

Original plan:

Every company's Workday site uses the same `data-automation-id` markup, so one adapter covers all ~2,300 postings.

- **Accounts** (`apply/accounts.py`):
  - One generated password per Workday site (host + tenant), stored in `~/.autoapply/accounts.yaml`
    (chmod 600, or the OS keyring if `keyring` is installed). The email comes from the resume.
  - Known site: fill sign-in. New site: fill the Create Account form. **The user clicks Create Account and
    handles email verification.**
  - The browser profile keeps sessions alive.
- **Flow:** Apply → "Apply Manually" (or "Autofill with Resume": upload, wait until idle, refill cleared
  fields) → My Information / My Experience / Application Questions / Voluntary Disclosures / Self Identify / Review.
  - Track the step with `data-automation-id="progressBar"`. The Phase 2 watcher re-fills each step.
- **Widgets:**
  - Dropdowns (`button[aria-haspopup=listbox]` + `promptOption`) and multi-select prompt search.
  - Dates split into MM / YYYY boxes.
  - "Add" buttons for work experience and education, filled from `MasterResume`.
- EEO and sponsorship questions follow `answers.SENSITIVE`: saved answers or ask the user, never guess.
- Needs the user present for real-site testing.

## Phase 5: iCIMS: parked (2026-12-31)

Parked with Phase 6: the user decided current coverage is good enough. Oracle (455 postings) and iCIMS (287) would add
only ~8% of the 9,278 cached list postings, and those jobs still show in search with best-effort filling.
Notes in case it's revived:

- The form lives in a cross-origin iframe (`icims_content_iframe`), so open the iframe's `src`
  (`?in_iframe=1`) directly.
- Sign-in and account handling reuse `accounts.py` from Phase 4. Multi-step handling comes from Phase 2.
- The layout differs by company: dry-run ~5 and fix the common failures. Needs the user present.

## Phase 6: Long tail (company sites, Oracle, Taleo, SuccessFactors, Pinpoint…): parked (2026-12-31)

Parked for the same reason as Phase 5. Hosts with 100+ postings, counted by domain from the cached lists: Oracle 455,
TikTok 355, Eightfold 190, ByteDance 173, UKG 154, Amazon 138, ADP 133, JazzHR 115, Meta 109. Taleo, SuccessFactors
and Pinpoint are below the top 40 domains. Notes in case it's revived:

- These stay on the generic adapter. Add a dedicated adapter only when a host reaches ~100 postings in
  the lists (re-count hosts periodically).
- Optional AI fallback for labels the scanner can't map: send the field list (labels + options) to
  `LLM.parse` to map each label to a standard answer key. It never invents facts; sensitive keys still need
  saved answers.
- Known limits: hard CAPTCHAs, SSO-only portals, and applications by email or PDF won't autofill. Those
  jobs open for the user to apply manually.

## Phase 7: More jobs, for any profession and level: planned, after the program mostly works

Start this once the current flow is mostly working (Phase 4's Workday runs confirmed). Goal: search is useful to
anyone, not mainly tech students. Today ~780 boards are read in full, mostly tech, and the search menu only covers
software, data, IT and product/design. Keryx knows 3,979 boards, but only its internship/new-grad rows are used.

Measured 2026-12-31 (US postings, matched on title words, any level; samples are the unread boards that answered):

| | US total | Healthcare | Sales | Accounting/finance | Trades/ops | Teaching | Retail/food |
|---|---|---|---|---|---|---|---|
| Have now | 44,467 | 139 | 2,247 | 1,991 | 1,519 | 61 | 22 |
| Sample: 108 Greenhouse/Ashby/Lever/Workable/BambooHR (1,307 unread) | 2,569 | 13 | 171 | 135 | 115 | 8 | 1 |
| Sample: 8 Oracle (289 unread)* | 650 | 105 | 30 | 41 | 23 | 9 | 16 |
| Sample: 10 SmartRecruiters (177 unread)* | 255 | 12 | 95 | 18 | 4 | 0 | 5 |
| Sample: 6 Workday (1,632 unread)* | 43 | 14 | 1 | 1 | 0 | 1 | 0 |

\* Asked only for "nurse" and "accountant", so other columns are undercounted. Scaled up, the first group is roughly
36,000 more US postings. Samples are small: treat these as orders of magnitude.

1. **Read the rest of Keryx's boards.**
   - Cache them for 24h, and don't let `--fresh` bypass that. Remember 404s as missing, never as an empty listing
     (that would hide feed jobs). Keep all requests in `base.request`.
   - Cap Workday at ~60 uncached boards per search and stop when rate-limited; coverage grows over repeated searches.
   - Skip these boards for the Internship level (Keryx already lists those). Add settings to turn this off or tune it.
   - Cost: at least 3 minutes for the first search of the day (0.35s between requests to one site).
2. **Better keywords on search-only sites.** Workday, Oracle and SmartRecruiters use only the first 3 keywords
   (`MAX_TERMS`), often all from one specialty. Take one per specialty in turn.
3. **Other professions in the menu.** Add healthcare, finance, sales & customer service, marketing, HR & admin,
   mechanical/electrical/civil engineering, trades & logistics, education, legal, and retail & hospitality to
   `presets.FIELDS` (the AI profile uses it too). Remove the software fallback (`or ["swe"]`) in `jobs/profile.py` and
   `cli_jobs.py`; use the resume's own titles, and never search with an empty keyword list.
4. **Optional sources needing a free key:** USAJobs (federal) and Adzuna (broad aggregator).

Tested and left out: amazon.jobs (its 24 matching software internships were already listed); Remotive, Himalayas, Jobicy
and Arbeitnow (little new for the US, tested with tech titles only); The Muse (API address returned a 404).

More search coverage also means more jobs on sites with best-effort filling: Oracle (Phase 6) and SmartRecruiters (Phase 3).
Reconsider parking Oracle when this starts.

---

## Testing each phase

- `uv run pytest -q`: local HTML fixtures for each adapter (no network).
- Real sites, dry runs only: `uv run autoapply apply <id> --dry-run --no-ai --no-tailor`. Check the summary
  table on 3+ postings per site.
- Steps past sign-in (Workday, iCIMS) are tested interactively with the user, who signs in and clicks Next/Submit.
