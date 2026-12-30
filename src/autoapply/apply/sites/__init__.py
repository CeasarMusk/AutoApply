"""Site adapters: what's different about each application site.

The scanner and filler are site-agnostic. An adapter only knows where the form lives, how to get to
it (cookie banners, "Apply" buttons), and any site-specific extras (Greenhouse's question API).
Sites without an adapter use Generic: best effort, you finish what it can't.

Adapters never click Submit, Create Account, or anything that sends the application.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from ...models import Job
from .. import scan

STEP_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const heads = [...document.querySelectorAll('h1, h2, h3, [role=heading], [data-automation-id=progressBar] [aria-current]')]
    .filter(vis).slice(0, 8).map(h => (h.innerText || '').trim().slice(0, 80));
  return location.href.split('#')[0] + '|' + heads.join('|');
}
"""

COOKIE_RE = re.compile(r"^\s*(accept( all)?( cookies)?|allow( all)?( cookies)?|i accept|i agree|agree( and close)?|got it)\s*$", re.I)
APPLY_RE = re.compile(r"^\s*(apply|start( my| your)? application|i'm interested)"
                      r"(\s+(now|online|manually|here|today|for this (job|position|role|opening)|to this (job|position|role)))*\s*$",
                      re.I)  # not "Apply with LinkedIn/Indeed": those sign you in elsewhere


def _settle(page, idle_ms: int = 8_000) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
        page.wait_for_load_state("networkidle", timeout=idle_ms)
    except Exception:
        pass
    page.wait_for_timeout(500)


class Site:
    """Default adapter: best effort on any site."""

    name = "generic"
    label = "company site"
    full_support = False  # True: the filler is tuned and tested for this site

    def form_url(self, job: Job) -> str:
        return job.apply_url or job.url

    def enrich(self, job: Job, fields: list[scan.Field], page=None) -> None:
        """Add details the page doesn't show (e.g. Greenhouse's question API)."""

    def sign_in(self, page, app, dry_run: bool = False) -> str | None:
        """On a sign-in page this adapter handles: fill it and return what to tell the user."""

    def needs_sign_in(self, page) -> bool:
        return False

    def before_scan(self, page, resume) -> None:
        """Get the page ready to scan, e.g. add an empty entry per job on the resume."""

    def scan(self, page) -> list[scan.Field]:
        return scan.scan(page)

    def known_values(self, fields: list[scan.Field], current: dict, app) -> dict[str, object]:
        """Answers only this site can work out, by field. None: leave it to the user, don't ask."""
        return {}

    def step_signature(self, page) -> str:
        """Changes when the form moves to another step/page. Filling fields must not change it."""
        try:
            return page.evaluate(STEP_JS)
        except Exception:
            return page.url

    def prepare(self, ctx, page):
        """Get from the posting to the form. Returns the page (tab) holding it."""
        dismiss_cookies(page)
        for _ in range(3):  # e.g. "Apply" → "Apply Manually"
            if len(self.scan(page)) >= 2:
                return page
            nxt = click_apply(ctx, page)
            if nxt is None:
                return page
            page = nxt
            dismiss_cookies(page)
        return page


CHALLENGE_RE = re.compile(r"verify(ing)? you are (a )?human|performing security verification|just a moment|"
                          r"checking your browser|are you a robot|^\s*security check\b", re.I)


def is_challenge(page) -> bool:
    """A bot check (Cloudflare, DataDome etc.) is in the way. You solve these; AutoApply never tries to."""
    try:
        if any("captcha-delivery.com" in f.url for f in page.frames):  # DataDome: the page itself is empty
            return True
        if page.locator("[data-automation-id=cloudflare_error]").count():  # Workday's: the text is in an iframe
            return True
        return bool(CHALLENGE_RE.search(page.title() + " " + page.inner_text("body")[:3000]))
    except Exception:
        return False


def dismiss_cookies(page) -> bool:
    try:
        if not re.search(r"cookie|consent|privacy", page.content()[:400_000], re.I):
            return False
        btn = page.get_by_role("button", name=COOKIE_RE)
        for i in range(min(btn.count(), 4)):
            if btn.nth(i).is_visible():
                btn.nth(i).click(timeout=3_000)
                page.wait_for_timeout(400)
                return True
    except Exception:
        pass
    return False


def click_apply(ctx, page):
    """Click a visible "Apply" link/button that leads to the form (never a form's submit button).
    Returns the page with the form (a new tab if one opened), or None if there was nothing to click."""
    for role in ("button", "link"):
        try:
            loc = page.get_by_role(role, name=APPLY_RE)
            n = loc.count()
        except Exception:
            continue
        for i in range(min(n, 6)):
            el = loc.nth(i)
            try:
                if not el.is_visible() or el.evaluate("e => (e.type === 'submit' && !!e.form) || !!e.closest('form')"):
                    continue
                tabs = len(ctx.pages)
                el.click(timeout=5_000)
            except Exception:
                continue
            return _after_click(ctx, page, tabs)
    return None


def _after_click(ctx, page, tabs: int):
    """The page showing the form after an Apply click: a new tab if one opened."""
    page.wait_for_timeout(1_500)
    target = ctx.pages[-1] if len(ctx.pages) > tabs else page
    _settle(target)
    return target


def _with_apply(url: str, tail: str = "/apply") -> str:
    """Posting URL → its form URL. Keeps the query string (tracking, source)."""
    u = urlsplit(url)
    path = re.sub(r"/apply/?$", "", u.path.rstrip("/"))
    return urlunsplit((u.scheme, u.netloc, path + tail, u.query, ""))


class Greenhouse(Site):
    name, label, full_support = "greenhouse", "Greenhouse", True

    def form_url(self, job: Job) -> str:
        # Regional boards (job-boards.eu.greenhouse.io) and embed links keep their own URL.
        if job.apply_url and re.search(r"\.(eu|anz)\.greenhouse\.io/|/embed/job_app", job.apply_url):
            return job.apply_url
        return f"https://job-boards.greenhouse.io/{job.company_slug}/jobs/{job.external_id}"

    def enrich(self, job: Job, fields: list[scan.Field], page=None) -> None:
        scan.enrich_greenhouse(fields, scan.greenhouse_questions(job.company_slug, job.external_id))

    def prepare(self, ctx, page):
        dismiss_cookies(page)
        return page


class Lever(Site):
    name, label, full_support = "lever", "Lever", True

    def prepare(self, ctx, page):
        return page


class Ashby(Site):
    name, label, full_support = "ashby", "Ashby", True

    def prepare(self, ctx, page):
        return page


class Workable(Site):
    name, label, full_support = "workable", "Workable", True

    def form_url(self, job: Job) -> str:
        url = job.apply_url or job.url
        # Short links (/j/<id>) and postings both have their form at …/apply/
        return _with_apply(url, "/apply/") if re.search(r"workable\.com/(?:[^?#]*/)?j/[^/?#]+", url) else url


class SmartRecruiters(Site):
    """The form is a separate app behind a DataDome bot check, opened by the posting's button."""

    name, label = "smartrecruiters", "SmartRecruiters"

    def prepare(self, ctx, page):
        dismiss_cookies(page)
        # An <a> without href, so it has no link role and click_apply can't see it.
        # "Apply with SmartR" is .js-smartr-oneclick: a sign-in, so never that one.
        btn = page.locator("a.js-oneclick, button.js-oneclick")
        for i in range(min(btn.count(), 6)):
            try:
                if not btn.nth(i).is_visible():
                    continue
                tabs = len(ctx.pages)
                btn.nth(i).click(timeout=5_000)
            except Exception:
                continue
            return _after_click(ctx, page, tabs)
        return super().prepare(ctx, page)


JOBVITE_FILES_JS = r"""
() => Object.fromEntries([...document.querySelectorAll('input[type=file][id^=file-input-]')].map(el => {
  const n = el.id.slice('file-input-'.length);
  const l = document.querySelector(`label[for="jv-paste-resume-textarea${n}"]`);
  const what = ((l && l.textContent) || '').match(/paste your (.+?) here/i);
  const b = what && [...document.querySelectorAll('[attachment-label]')].find(x => x.getAttribute('attachment-label') === what[1]);
  return [el.id, { label: what ? what[1] : '', required: !!b && b.getAttribute('aria-required') === 'true' }];
}))
"""


class Jobvite(Site):
    name, label, full_support = "jobvite", "Jobvite", True

    def form_url(self, job: Job) -> str:
        url = job.apply_url or job.url
        return _with_apply(url) if re.search(r"jobvite\.com/.*?/job/[^/?#]+", url) else url

    def prepare(self, ctx, page):
        # Some companies show a data-consent page first. Agreeing to it is the user's call, and its
        # "I agree" button looks like a cookie banner's, so click nothing here.
        return page

    def enrich(self, job: Job, fields: list[scan.Field], page=None) -> None:
        """Upload inputs sit in a detached popup; its hidden label says which document it's for."""
        if page is None:
            return
        try:
            files = page.evaluate(JOBVITE_FILES_JS)
        except Exception:
            return
        for f in fields:
            info = files.get(f.id or "") if f.kind == "file" and f.frame == 0 else None
            if info and info["label"]:
                f.label, f.required = info["label"], f.required or info["required"]
        # The consent page has a leftover upload that belongs to no question.
        fields[:] = [f for f in fields if f.label or f.kind != "file"]


from .workday import Workday  # noqa: E402  (needs Site and the helpers above)

ADAPTERS: dict[str, Site] = {s.name: s for s in (Greenhouse(), Lever(), Ashby(), Workable(), SmartRecruiters(), Jobvite(), Workday())}
LABELS = {"icims": "iCIMS", "bamboohr": "BambooHR", "oracle": "Oracle Cloud", "remoteok": "Remote OK",
          "keryx": "company site", "github": "company site", "web": "company site"}


def for_job(job: Job) -> Site:
    if job.source in ADAPTERS:
        return ADAPTERS[job.source]
    from ...sources.github_lists import site_for

    site = site_for(job.apply_url or job.url)
    if site in ADAPTERS:
        return ADAPTERS[site]
    generic = Site()
    generic.label = LABELS.get(site if site != "web" else job.source, "company site")
    return generic


def describe(source: str) -> tuple[str, bool]:
    """(site name, fully supported?) for a job source."""
    if source in ADAPTERS:
        return ADAPTERS[source].label, ADAPTERS[source].full_support
    return LABELS.get(source, source), False
