"""Workday (*.myworkdayjobs.com): an account per employer, then a multi-step form.

Every employer uses the same markup (`data-automation-id`), so one adapter covers them all. It fills
the sign-up / sign-in form and each step. You click Create Account, Sign In, Save and Continue and
Submit, and tick the consent boxes yourself.
"""

from __future__ import annotations

import json
import re

from ...models import Job
from .. import accounts, scan
from ..answers import normalize, plausible, to_iso_date
from . import Site, _with_apply, click_apply, dismiss_cookies, is_challenge

AID = '[data-automation-id="{}"]'

STATE_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const shown = id => [...document.querySelectorAll(`[data-automation-id="${id}"]`)].some(vis);
  const active = document.querySelector('[data-automation-id=progressBarActiveStep]');
  const label = active ? (active.querySelector('label:last-of-type') || active).innerText || '' : '';
  const step = label.replace(/\s+/g, ' ').trim();
  // The sign-in form lingers for a moment after the next step has started loading.
  const past = !!step && !/create account|sign in/i.test(step);
  const form = past ? '' : shown('verifyPassword') ? 'create' : shown('password') ? 'signin' : '';
  const main = document.querySelector('#mainContent');
  const loading = !!document.querySelector('[data-automation-id=applyFlowLoadingPage]');
  const field = [...document.querySelectorAll('[data-automation-id^=formField]')].some(f => !f.closest('[data-automation-id=signInContent]'));
  const body = !!document.querySelector('[data-automation-id^=applyFlow][data-automation-id$=Page]:not([data-automation-id=applyFlowPage]):not([data-automation-id=applyFlowLoadingPage])');
  return { step, form, url: location.origin + location.pathname, fields: !loading && (field || body),
           blank: !!main && !(main.innerText || '').trim() };
}
"""

# Tags Workday's own widgets (dropdown buttons, search boxes, split dates, checkbox lists) and hides
# their inner inputs from the generic scanner.
WIDGETS_JS = r"""
(prefix) => {
  window.__aaRetag = null;
  for (const el of document.querySelectorAll('[data-aa], [data-aa-skip]'))
    for (const a of ['data-aa', 'data-aa-opt', 'data-aa-kind', 'data-aa-part', 'data-aa-skip']) el.removeAttribute(a);
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const clean = s => (s || '').replace(/[✱*]/g, ' ').replace(/\s+/g, ' ').trim();
  const out = [];
  let n = 0;
  const wrap = el => el.closest('[data-automation-id^=formField]');
  const label = (el, box) => {
    const byFor = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    const l = (box && box.querySelector('legend')) || byFor || (box && box.querySelector('label'));
    return l ? l.innerText : (el.getAttribute('aria-label') || '').replace(/\s*(select one)?\s*(required)?\s*$/i, '');
  };
  const add = (el, box, kind, els, extra) => {
    const raw = label(el, box), id = prefix + (n++);
    for (const e of els) { e.setAttribute('data-aa', id); e.setAttribute('data-aa-skip', ''); if (kind !== 'checkboxes') e.setAttribute('data-aa-kind', kind); }
    out.push(Object.assign({ aa: id, kind, label: clean(raw).slice(0, 400), name: el.name || null, id: el.id || null, options: [], multiple: false,
      required: /\*/.test(raw) || els.some(e => e.getAttribute('aria-required') === 'true' || e.required) || /\brequired$/i.test(el.getAttribute('aria-label') || '') }, extra || {}));
  };

  for (const b of document.querySelectorAll('button[aria-haspopup=listbox]')) {
    if (!vis(b) || b.closest('header, [data-automation-id=header]')) continue;
    const box = wrap(b);
    add(b, box, 'listbox', [b]);
    if (box) box.querySelectorAll('input').forEach(i => i.setAttribute('data-aa-skip', ''));
  }
  for (const c of document.querySelectorAll('[data-automation-id=multiSelectContainer]')) {
    const i = c.querySelector('input:not([type=hidden])');
    if (!i || !vis(c)) continue;
    add(i, wrap(c), 'prompt', [i]);
    c.querySelectorAll('input').forEach(x => x.setAttribute('data-aa-skip', ''));
  }
  const dates = new Map();
  for (const i of document.querySelectorAll('input[data-automation-id^=dateSection]')) {
    const part = (i.getAttribute('data-automation-id').match(/dateSection(Month|Day|Year)/) || [])[1];
    const box = wrap(i) || i.closest('[data-automation-id=dateInputWrapper]');
    if (!part || !box) continue;
    i.setAttribute('data-aa-part', part.toLowerCase());
    if (!dates.has(box)) dates.set(box, []);
    dates.get(box).push(i);
  }
  for (const [box, els] of dates) if (vis(box)) add(els[0], box, 'dateparts', els);
  for (const box of document.querySelectorAll('[data-automation-id^=formField]')) {
    const els = [...box.querySelectorAll('input[type=checkbox]')];
    if (els.length < 2) continue;
    const text = e => { const l = (e.id && document.querySelector(`label[for="${CSS.escape(e.id)}"]`)) || e.closest('label'); return clean(l && l.innerText); };
    els.forEach((e, i) => e.setAttribute('data-aa-opt', String(i)));
    add(box, box, 'checkboxes', els, { options: els.map(text), multiple: true });
  }
  return out;
}
"""

# Workday rebuilds a field after it changes, dropping our tags. Its ids stay the same, so remember
# which tags each id had and put them back (scan.READ_JS and fill call this).
RETAG_JS = r"""
() => {
  const ATTRS = ['data-aa', 'data-aa-opt', 'data-aa-kind', 'data-aa-part', 'data-aa-skip'];
  const known = [...document.querySelectorAll('[data-aa]')].filter(e => e.id)
    .map(e => [e.id, ATTRS.filter(a => e.hasAttribute(a)).map(a => [a, e.getAttribute(a)])]);
  window.__aaRetag = () => {
    for (const [id, attrs] of known) {
      const e = document.getElementById(id);
      if (e && !e.hasAttribute('data-aa')) attrs.forEach(([a, v]) => e.setAttribute(a, v));
    }
  };
}
"""

# For every tagged field: its place on the page, and the repeated entry ("Work Experience 2") it's in.
PLACE_JS = r"""
() => {
  const seen = {};
  let n = 0;
  const ENTRY = /^(work experience|education|websites?) (\d+)$/i;
  const text = el => (el && el.textContent || '').replace(/\s+/g, ' ').trim();
  for (const el of document.querySelectorAll('[data-aa]')) {
    const id = el.getAttribute('data-aa');
    if (id in seen) continue;
    const info = seen[id] = { order: n++, kind: '', index: 0, part: '', section: '', resume: false, uploaded: false };
    const box = el.closest('[data-automation-id^=formField]');
    if (box) info.part = box.getAttribute('data-automation-id').replace(/^formField-?/, '');
    for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
      const names = (node.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(i => text(document.getElementById(i)));
      const m = [...names, text(node.querySelector('h2, h3, h4, h5'))].map(t => t.match(ENTRY)).find(Boolean);
      if (m) { info.kind = m[1].toLowerCase(); info.index = +m[2]; break; }
    }
    if (el.type === 'file') {
      // The field itself only says "Upload a file (5MB max)"; the section's heading says what it's for.
      const group = el.closest('[role=group][aria-labelledby]');
      if (group) {
        info.section = text(document.getElementById(group.getAttribute('aria-labelledby'))) || text(group.querySelector('h2, h3, h4, h5'));
        info.uploaded = !!group.querySelector('[data-automation-id^=file-upload-item]') || /[\w)-]\.(pdf|docx?|rtf|txt)\b/i.test(group.innerText);
      }
      info.resume = /resume|\bcv\b/i.test(info.section + ' ' + ((box && box.getAttribute('data-fkit-id')) || ''));
    }
  }
  return seen;
}
"""

SECTION_JS = r"""
([title, tag]) => {
  const text = el => (el.textContent || '').replace(/\s+/g, ' ').trim();
  const heads = [...document.querySelectorAll('h2, h3, h4, h5')];
  const count = heads.filter(h => new RegExp('^' + title + 's? \\d+$', 'i').test(text(h))).length;
  document.querySelectorAll('[data-aa-add]').forEach(b => b.removeAttribute('data-aa-add'));
  const head = heads.find(h => new RegExp('^' + title + 's?$', 'i').test(text(h)));
  for (let node = head && head.parentElement; node && node !== document.body; node = node.parentElement) {
    // Stop once we've climbed out into the neighbouring sections.
    if ([...node.querySelectorAll('h2, h3, h4, h5')].some(h => h !== head && !/ \d+$/.test(text(h)))) break;
    const b = [...node.querySelectorAll('button')].filter(b => /^add( another)?$/i.test(text(b))).pop();
    if (b) { b.setAttribute('data-aa-add', tag); return { count, button: true }; }
  }
  return { count, button: false };
}
"""

ENTRY_KIND = {"work experience": "work", "education": "education", "website": "website", "websites": "website"}
# Remember the email you sign up or in with, in case you change what was filled. Never the password.
EMAIL_JS = """() => {
  const e = document.querySelector('input[data-automation-id=email]');
  if (e && !e.__aa) { e.__aa = true; e.addEventListener('input', () => { window.__aaEmail = e.value; }); }
}"""
SECTIONS = {"work": "Work Experience", "education": "Education", "website": "Website"}
CONSENT_RE = re.compile(r"\b(consent|agree|acknowledge|certify|terms|privacy)\b", re.I)
MAX_ENTRIES = 15
MAX_SKILLS = 40


def _date(value: str | None) -> str | None:
    """A resume date for split boxes. A bare year stays a bare year: to_iso_date would invent a month."""
    value = (value or "").strip()
    return value if re.fullmatch(r"\d{4}", value) else to_iso_date(value)


class Workday(Site):
    name, label = "workday", "Workday"  # full_support once 3 employers run with no failed fields

    def form_url(self, job: Job) -> str:
        url = job.apply_url or job.url
        if not re.search(r"/job/[^?#]+", url):
            return url
        return _with_apply(re.sub(r"/apply/[^?#]*", "/apply", url), "/apply/applyManually")

    # -- where are we ------------------------------------------------------------

    def _state(self, page) -> dict:
        try:
            return page.evaluate(STATE_JS)
        except Exception:
            return {"step": "", "form": "", "url": page.url, "fields": False, "blank": False}

    def step_signature(self, page) -> str:
        s = self._state(page)
        return f"{s['url']}|{s['step']}|{s['form']}"

    def needs_sign_in(self, page) -> bool:
        s = self._state(page)
        return bool(s["form"]) or bool(re.search(r"create account|sign in", s["step"], re.I))

    def _wait_for_form(self, page, timeout_ms: int = 15_000) -> dict:
        """Steps load after the page says it's done."""
        s = self._state(page)
        for _ in range(timeout_ms // 500):
            if s["form"] or (s["fields"] and not self.needs_sign_in(page)):
                break
            if is_challenge(page):
                break
            page.wait_for_timeout(500)
            s = self._state(page)
        return s

    def prepare(self, ctx, page):
        dismiss_cookies(page)
        for _ in range(3):  # Apply → Apply Manually, if the direct link landed on the posting
            s = self._state(page)
            if s["step"] or s["form"] or is_challenge(page):
                return page
            nxt = click_apply(ctx, page)
            if nxt is None:
                return page
            page = nxt
        return page

    # -- account -----------------------------------------------------------------

    def sign_in(self, page, app, dry_run: bool = False) -> str | None:
        """Fill the sign-up or sign-in form. Returns what to tell the user, or None if we're past it."""
        if is_challenge(page):
            return None
        s = self._wait_for_form(page)
        site = accounts.site_key(page.url)
        book = accounts.Accounts.load()
        saved = book.get(site) if site else None
        if s["blank"]:  # Cloudflare blocks the form's requests without showing its check
            return ("Workday's page opened but the form didn't load; its bot check is probably blocking this browser. Reload "
                    "the page and solve the check if one appears. If it stays empty, apply in your normal browser "
                    f"(`job open {app.job.id}`).")
        if not self.needs_sign_in(page):
            if saved and s["step"] and not dry_run:
                book.confirm(site)
                try:
                    typed = page.evaluate("() => window.__aaEmail || ''").strip()  # you corrected the email
                except Exception:
                    typed = ""
                if plausible("email", typed):
                    book.set_email(site, typed)
            return None
        if not s["form"]:
            return ("This employer needs an account. Choose how to sign in (usually “Sign in with email”); "
                    "AutoApply fills the form when it appears.")
        options = (saved.email if saved else None, app.store.standard.get("email"), app.facts.values.get("email"))
        email = next((str(e) for e in options if plausible("email", e)), None)
        try:
            page.evaluate(EMAIL_JS)
        except Exception:
            pass
        if email:
            self._fill_if_empty(page, "email", str(email))
        if dry_run:
            return "Workday needs an account here. A dry run stops at this page: it doesn't create or use one."
        if not site:
            return "I don't recognize this sign-in page's address, so I didn't fill a password. Sign in yourself."
        if s["form"] == "signin":
            password = book.password(site) if saved else None
            if not password:
                return (f"No saved login for {site}. Sign in yourself, or click “Create Account” to make one. "
                        f"To save a login you already have: `accounts set {page.url.split('?')[0]}`.")
            self._fill_if_empty(page, "password", password)
            return "Filled your saved login. Click “Sign In” yourself."
        if saved and saved.state == "confirmed":
            return "You already have an account here. Click the “Sign In” link below the form and I'll fill it in."
        if not email:
            return "No email in your resume, so I can't fill the account form. Create the account yourself."
        password = book.password(site) if saved else None
        if not password:
            saved = book.create(site, str(email))
            password = book.password(site)
        self._fill_if_empty(page, "password", password)
        self._fill_if_empty(page, "verifyPassword", password)
        where = "your system keyring" if saved.where == "keyring" else \
            "~/.autoapply/accounts.yaml (no system keyring available; only you can read the file)"
        return (f"Filled a new account for {email}. The password is saved in {where}. Tick any consent box, click "
                "“Create Account” yourself, and verify your email if asked. If the site says you already have an "
                f"account, sign in and save it with `accounts set {page.url.split('?')[0]}`.")

    def _fill_if_empty(self, page, automation_id: str, value: str) -> None:
        box = page.locator(f'input{AID.format(automation_id)}:visible').first
        try:
            if not box.evaluate("e => e.value !== ''"):  # only whether it's empty, never what's in it
                box.fill(value, timeout=5_000)
        except Exception:
            pass  # don't re-raise: Playwright's message would include the value

    # -- form --------------------------------------------------------------------

    def _links(self, resume, has_linkedin: bool) -> list[str]:
        urls = [x.url if x.url.startswith("http") else f"https://{x.url}" for x in resume.contact.links]
        return [u for u in urls if not (has_linkedin and "linkedin." in u.lower())]

    def _has_linkedin(self, page) -> bool:
        try:
            return page.locator("label:visible", has_text=re.compile("linkedin", re.I)).count() > 0
        except Exception:
            return False

    def before_scan(self, page, resume) -> None:
        """Add empty work / education / website entries for what's on the resume, in sections that have none."""
        if resume is None or not re.search(r"my experience", self._state(page)["step"], re.I):
            return
        self._wait_for_form(page)
        want = {"work": len(resume.experience), "education": len(resume.education),
                "website": len(self._links(resume, self._has_linkedin(page)))}
        for tag, title in SECTIONS.items():
            have = page.evaluate(SECTION_JS, [title, tag])
            if have["count"]:
                continue  # already has entries: yours, or ours from an earlier scan
            for i in range(min(want[tag], MAX_ENTRIES)):
                if not have["button"]:
                    break
                try:
                    page.locator(f'[data-aa-add="{tag}"]').first.click(timeout=5_000)
                except Exception:
                    break
                for _ in range(20):
                    page.wait_for_timeout(150)
                    have = page.evaluate(SECTION_JS, [title, tag])
                    if have["count"] > i:
                        break
                else:
                    break  # nothing appeared: don't keep clicking

    def scan(self, page) -> list[scan.Field]:
        if self.needs_sign_in(page):
            return []  # sign_in() handles it
        try:
            widgets = [scan.Field(**w) for w in page.evaluate(WIDGETS_JS, scan.tag_prefix("wd"))]
        except Exception:
            widgets = []
        fields = [f for f in [*widgets, *scan.scan(page)] if f.frame == 0]
        places = page.evaluate(PLACE_JS) if fields else {}
        out = []
        for f in fields:
            p = places.get(f.aa)
            if p is None:
                continue
            if p["kind"]:
                f.entry = f"{ENTRY_KIND[p['kind']]} {p['index']}"
                f.label = f"{p['kind'].title()} {p['index']}: {f.label}"
            if f.kind == "file":
                if p["uploaded"]:
                    continue  # uploading again would attach it twice
                if p["resume"]:
                    f.label = "Resume/CV"
                elif p["section"]:
                    f.label = f"{p['section']}: {f.label}" if f.label else p["section"]
            if f.kind == "prompt" and p["part"].lower() == "skills":
                f.label, f.entry, f.multiple = "Skills", "skills", True
            if re.match(r"disability", p["part"], re.I):
                f.label = "Disability status"
            if f.label or f.kind == "file":
                f.name = f.name or p["part"]
                out.append(f)
        if out:
            page.evaluate(RETAG_JS)
        return sorted(out, key=lambda f: places[f.aa]["order"])

    def known_values(self, fields: list[scan.Field], current: dict, app) -> dict[str, object]:
        """{field: value} for what this adapter answers itself. None: leave it to the user, don't ask or guess."""
        out: dict[str, object] = {}
        entries: dict[str, list[scan.Field]] = {}
        for f in fields:
            if f.entry == "skills":
                groups = app.history.skills if app.history else []
                out[f.aa] = list(dict.fromkeys(s for g in groups for s in g.items))[:MAX_SKILLS] or None
                continue
            if f.entry:
                entries.setdefault(f.entry, []).append(f)
                continue
            q = normalize(f.label)
            if q in ("date", "today s date"):
                out[f.aa] = None  # dates your signature
            elif f.kind == "checkbox" and CONSENT_RE.search(f.label):
                out[f.aa] = None
            elif q == "phone extension":
                out[f.aa] = None
            elif q in ("phone number", "phone") and any("phone code" in normalize(x.label) for x in fields):
                phone = str(app.store.standard.get("phone") or app.facts.values.get("phone") or "")
                if phone:
                    out[f.aa] = re.sub(r"^\+1[\s.-]*", "", phone)  # the country code has its own field
        resume = app.history
        if resume is None:
            return {**out, **{f.aa: None for fs in entries.values() for f in fs}}
        links = self._links(resume, any("linkedin" in f.label.lower() for f in fields))
        for entry, fs in entries.items():
            kind, i = entry.split()
            items = {"work": resume.experience, "education": resume.education, "website": links}[kind]
            item = items[int(i) - 1] if int(i) <= len(items) else None
            values = {f.aa: self._entry_value(kind, f, item) for f in fs} if item else {}
            # An entry that's already filled with something else is yours: don't mix ours into it.
            if any(current.get(f.aa) and f.kind == "text" and normalize(str(current[f.aa])) != normalize(str(values.get(f.aa) or ""))
                   for f in fs):
                values = {}
            for f in fs:
                out[f.aa] = values.get(f.aa)
                if kind == "work" and item and (item.end or "").strip().lower() in ("present", "current") and self._is_end(f):
                    f.required = False  # goes away once "I currently work here" is ticked
        return out

    @staticmethod
    def _is_end(f: scan.Field) -> bool:
        return f.kind in ("dateparts", "text") and bool(re.match(r"(to\b|end)", normalize(f.label.split(": ", 1)[-1])))

    def _entry_value(self, kind: str, f: scan.Field, item):
        q = normalize(f.label.split(": ", 1)[-1])
        if kind == "website":
            return item if re.search(r"\burl\b|website|link", q) else None
        if self._is_end(f):
            return None if (item.end or "").strip().lower() in ("present", "current") else _date(item.end)
        if re.match(r"(from\b|start|first year)", q):
            return _date(item.start)
        if q.startswith("last year"):
            return _date(item.end)
        if kind == "work":
            if f.kind == "checkbox":
                current = (item.end or "").strip().lower() in ("present", "current")
                return "Yes" if current and "current" in q else None
            if "title" in q:
                return item.title
            if re.match(r"(company|employer)", q):
                return item.company
            if q.startswith("location"):
                return item.location
            if "description" in q or "responsibilit" in q:
                return "\n".join(f"- {b.text}" for b in item.bullets) or None
            return None
        if re.search(r"school|university|college|institution", q):
            return item.school
        if q.startswith("degree"):
            return item.degree
        if re.search(r"field of study|major|discipline", q):
            return item.field
        if re.search(r"overall result|\bgpa\b|grade", q):
            return re.split(r"\s*/", item.gpa)[0] if item.gpa else None  # "3.8/4.0"
        return None


# ---------------------------------------------------------------------------
# --save-markup
# ---------------------------------------------------------------------------

SANITIZE_JS = r"""
() => {
  const d = (document.querySelector('#root') || document.body).cloneNode(true);
  d.querySelectorAll('script, style, noscript, iframe, svg, img, header, [data-automation-id=header], [data-automation-id=footerContainer]').forEach(e => e.remove());
  d.querySelectorAll('input').forEach(e => { for (const a of ['value', 'checked', 'aria-checked', 'aria-valuenow', 'aria-valuetext']) e.removeAttribute(a); });
  d.querySelectorAll('textarea, [contenteditable]').forEach(e => { e.textContent = ''; });
  d.querySelectorAll('option').forEach(e => e.removeAttribute('selected'));
  d.querySelectorAll('button[aria-haspopup=listbox]').forEach(e => { e.textContent = 'VALUE'; e.removeAttribute('aria-label'); e.removeAttribute('value'); });
  d.querySelectorAll('[data-automation-id=selectedItem], [data-automation-id=promptAriaInstruction], [data-automation-id^=file-upload-item], [data-automation-id=dateSectionDisplay], [data-automation-id^=dateSection][id$=display]')
    .forEach(e => { e.textContent = 'VALUE'; for (const a of ['title', 'aria-label', 'id']) e.removeAttribute(a); });
  d.querySelectorAll('[id^=hiddenDateValueId], [data-automation-id=inputAlert], [data-automation-id=errorHeading] [id^=hint]').forEach(e => { e.textContent = 'VALUE'; });
  d.querySelectorAll('[aria-checked]').forEach(e => e.removeAttribute('aria-checked'));
  return d.outerHTML;
}
"""


def save_markup(page, folder, step: str, resume) -> None:
    """Save a step's structure without the user's answers. The Review step is all answers, so it's skipped."""
    if re.search(r"review", step, re.I):
        return
    html = page.evaluate(SANITIZE_JS)
    if resume is not None:  # belt and braces: greetings and labels can repeat contact details
        c = resume.contact
        for text in filter(None, [c.name, *(c.name or "").split(), c.email, c.phone, c.location, *(x.url for x in c.links)]):
            if len(text) > 2:
                html = re.sub(rf"(?<!\w){re.escape(text)}(?!\w)", "REDACTED", html, flags=re.I)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    n = len(list(folder.glob("*.html"))) + 1
    path = folder / f"{n:02d}-{re.sub(r'[^a-z0-9]+', '-', step.lower()).strip('-') or 'page'}.html"
    path.write_text(html)
    path.chmod(0o600)


def save_trace(folder, trace: list[dict] | None) -> None:
    """How each search box behaved (timing, icons, row structure), without what was typed or found."""
    if not trace:
        return
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "search-boxes.jsonl"
    with path.open("a") as f:
        for item in trace:
            f.write(json.dumps(item) + "\n")
    path.chmod(0o600)
    trace.clear()
