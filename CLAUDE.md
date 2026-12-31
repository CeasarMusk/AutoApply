# AutoApply

Python CLI (typer + rich + questionary) that keeps one master resume, finds jobs on public ATS
boards, tailors a one-page resume per job, and fills Greenhouse / Lever / Ashby application forms
in a Playwright browser. The user reviews and clicks Submit; the program never submits.

## Commands
- Run: `uv run autoapply` (interactive console) or `uv run autoapply <cmd>`
- Tests: `uv run pytest -q` (fast, ~4s; browser tests use local HTML and skip if Chromium is missing)
- Browser: `uv run playwright install chromium`
- Try a form without submitting: `uv run autoapply apply <job_id> --dry-run --no-ai --no-tailor`
  (screenshot at `~/.autoapply/out/dry-run-<id>.png`; it's ~1280x6500, so crop it or check the summary table instead of reading it whole)

## Layout (src/autoapply/)
- `cli.py`: root app, `init`, `resume ...` (import/build/edit/show/validate/transcript/github), `usage`
- `cli_ai.py`: `ai` (provider status + picker, also used by `init`), `ai use <provider> [--model]`
- `cli_queue.py`: `queue build/show/add/remove/clear/order/run` (apply queue; `run` calls `cli_apply.apply_one`)
- `cli_jobs.py`: `search`, `jobs`, `job show/open/save/ignore/reset`, `companies`, `profile`
- `cli_apply.py`: `apply` (wraps `apply_one`, which returns an outcome instead of exiting), `tailor`, `answers ...`; tailoring choice menu (use/preview/redo/original)
- `cli_accounts.py`: `accounts list/show/set/forget` (Workday logins)
- `picker.py`: searchable select/checkbox for long option lists (type to filter, ranked: "+1" → phone codes, "us"/"united" → United States, "austin tx" → "Austin, TX"; ↑/↓ moves, Tab checks in multi-select)
- `job_table.py`: full-screen job table for `search`/`jobs` (UI only; `TableState` is testable without a terminal; `--plain` or a non-terminal prints `cli_jobs._table` instead); its keys call `jobs/actions.py` (queue/save/ignore/undo; never re-marks applied or closed jobs)
- `shell.py`: interactive console: OPTIONS (`set X`), JOB_SHORTCUTS (`use <id>` then `apply`), HELP, banner
- `config.py`: `~/.autoapply` paths (`AUTOAPPLY_HOME` overrides), `Config` model, `keep_document`
- `models.py`: `MasterResume` (pydantic, stable ids) + sqlite tables `Job`, `Application`, `QueueItem`, `LLMUsage`
- `llm/client.py`: `LLM.parse(task, system, content, output_format)` → validated pydantic object; backends `claude-code` (subscription via `claude -p`, default), `api`, and `ollama` (local; JSON-schema `format`, PDFs → text, one retry on invalid JSON)
- `sources/`: fetchers per ATS (greenhouse, lever, ashby, smartrecruiters, workable, bamboohr, workday, oracle) + feeds (remoteok; `github_lists.py` = SimplifyJobs lists: adds their ATS boards to search + lists other sites as jobs, cached 1h in `~/.autoapply/cache`), each with `fetch(http, slug, query=())` and `detail()`; `base.py` = polite requests (per-host spacing, 429 back-off), `Listing.complete`; boards are cached per board for `search_cache_minutes` (`search --fresh` bypasses), and `fetch_all` re-asks a cached board when a feed/Keryx lists a newer posting it lacks; `urls.py` = URL → (ats, slug, job id); `keryx.py` = offline internship/new-grad list (bundled in `sources/data/`, `keryx sync`, live board checks); `starter.py` = built-in company list
- `jobs/details.py`: fetches a missing description on demand (Keryx/Workday listings have none)
- `jobs/`: `queue.py` apply queue (`QueueItem` table; sources last/saved/all, orders match/recent; `search` saves its matches to `last_search.json`), `search.py` filters, `rank.py` local 0-100 match score (no AI), `profile.py` one cached AI call → search profile, `presets.py` search menu
- `resume/`: `importer.py` (file → MasterResume via Claude), `store.py` (YAML + id assignment), `builder.py` (menu editor), `github.py` (profile → projects: basic = README summary/features, deep = languages + manifests + AI bullets checked with `tailor.check_rewrite` against the repo text), `validate.py`, `review.py`, `tailor.py` (AI picks by id + rewrite guard), `render.py` (Jinja HTML → PDF via Chromium, fits one page)
- `apply/`: `scan.py` (JS form scanner → `Field`s; Greenhouse API enrichment), `fill.py` (fills one field per kind), `answers.py` (standard question keys, `AnswerStore`, `match_option`, `to_iso_date`), `runner.py` (`Applier`: plan → draft essays → ask unknowns → fill → summary → learn edits), `essay.py`
  - `cover.py`: cover letter per job (AI draft + `check` against the resume → PDF + editable `cover_letter.txt` in `config.job_dir`); the menu is `Applier.ask_cover_letter`. `cover.save` runs its own browser, so call it on `runner._pool`
  - `accounts.py`: one account per Workday host+tenant (`accounts.yaml`; password in the system keyring, or in that 0600 file without one)
  - `apply/sites/`: per-site adapters (`for_job`): form URL, `prepare` (cookie banner, click "Apply"), `enrich`, `step_signature`, plus `sign_in` / `before_scan` / `scan` / `known_values` (used by `workday.py`: account forms, adding work/education entries, its own widgets). Greenhouse/Lever/Ashby/Workable/Jobvite are full support; SmartRecruiters has an adapter but is best effort; every other site runs the generic adapter (best effort). `runner.wait_for_user` re-scans automatically when the step/URL/tab changes.

## Rules
- Never click Submit or press Enter in form inputs (Enter can submit). One exception, asked for by the user: Workday's Skills box only searches on Enter, so `fill._enter_to_search` presses it there, after checking the cursor is in that box and there's no `<form>` around it. Don't widen it. The user submits. Adapters may click "Apply"-type links to reach a form, never Submit / Create Account / sign-in, and never touch bot checks (CAPTCHA, Cloudflare). Password fields are never scanned or read; `Workday.sign_in` only fills a password saved for that exact https host+tenant, never in a dry run, and it must never reach plans, summaries or logs; honeypot fields are dropped.
- Tailoring/essays must never invent facts: tailoring selects master items by id; `tailor.check_rewrite` rejects rewrites adding numbers or terms not in the master resume.
- Sensitive answers (work auth, sponsorship, EEO, salary: `answers.SENSITIVE`) are never guessed from the resume; only saved answers or the user.
- Personal data lives in `~/.autoapply`, never in the repo.
- Real-site checks: dry runs only. Ask before running real AI calls (tailor/essays) when a unit test would do.
- Don't hammer job boards: go through `base.request` (spacing + back-off), keep live Keryx checks capped, and only
  mark jobs closed from a `Listing` with `complete=True` (Workday/Oracle fetches are searches, never complete).
- Refresh the bundled Keryx snapshot with `uv run python scripts/update_keryx_snapshot.py [keryx checkout]`.

## Gotchas learned on real forms
- Ashby: inputs may have no id/name; multi-select checkboxes each get their own `name` (grouped by `-labeled-checkbox-N` id); required shown only via CSS; resume parsing can blank fields late (runner refills cleared fields).
- Lever: parses the uploaded resume and overwrites fields → uploads happen first, then `fill.wait_until_idle`.
- Workable: the real radio/checkbox is `aria-hidden` inside a `[role=radio]`/`[role=checkbox]` box; click the box, and wait for the re-render (`fill._check`; never force clicks, they can hit a cookie banner). Address is pre-filled with the site's guess.
- Jobvite: upload inputs sit in a detached popup named by a hidden "paste your X here" label (`Jobvite.enrich`); the consent page is the user's to accept.
- SmartRecruiters: the form opens from an `<a>` without href, behind a DataDome check that blocks the automated browser even after the user solves the captcha. Don't work around it; the user applies in their normal browser.
- Workday: Cloudflare answers quick repeated visits with a 429 "Security Check" (seen 2026-12-30 after a few parallel headless loads). Test one posting at a time; don't work around it.
- Workday, checked against a real form up to My Experience (later steps still use expected markup): dropdowns are buttons (`listbox`); search boxes (`prompt`) search when their search icon is clicked, except Skills, which only searches on Enter and shows a "No Items." before it has searched; `fill._wait_for_results` watches the page's requests, so never add fixed waits; a result must be picked (exact matches only, else `pick_choices` shows the site's options in the terminal and remembers the pick); long lists only build the rows in view, so read them with `scan.all_options` (scrolls) and `show_option` before clicking; dates are split boxes (`dateparts`). It rebuilds fields after they change, dropping `data-aa` tags but keeping ids: `__aaRetag` restores them. The sign-in form lingers while the next step loads. `apply <id> --save-markup` (hidden) saves each step's structure without answers to `~/.autoapply/out/markup-<id>/`. `search-boxes.jsonl` there records how each search box behaved: read it first when one fails.
- Greenhouse: the phone field keeps a hidden list of country codes in the page, and "Location (City)" has no options until you type. Only visible options belong to an open dropdown (`scan.open_list`).
- Coinbase's Greenhouse board redirects to coinbase.com behind Cloudflare; the user solves the check in the visible browser.
- Location fields need real keystrokes + picking a suggestion (`fill._type_place`).
- "Authorized to work *without* sponsorship" is a separate key from "require sponsorship" (opposite meaning).
