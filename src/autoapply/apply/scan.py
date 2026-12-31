"""Find the questions on an application form.

A generic DOM scan (labels, options, required flags) works on Greenhouse, Lever and Ashby;
for Greenhouse it's enriched with the job's question list from the public API, which has
clean labels and the options of the custom dropdowns.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

import httpx

from ..sources.base import USER_AGENT

KINDS = ("text", "textarea", "select", "combobox", "date", "monthyear", "radio", "checkboxes", "checkbox", "yesno", "file",
         "listbox", "prompt", "dateparts")  # the last three: Workday widgets, found by sites/workday.py


@dataclass
class Field:
    aa: str  # data-aa attribute we tag the element(s) with
    kind: str
    label: str
    required: bool = False
    options: list[str] = field(default_factory=list)
    multiple: bool = False
    name: str | None = None
    id: str | None = None
    frame: int = 0  # index into page.frames
    entry: str | None = None  # "work 2": belongs to a repeated resume entry, not a general question

    @property
    def is_essay(self) -> bool:
        return self.kind == "textarea"


SCAN_JS = r"""
(prefix) => {
  const clean = s => (s || '').replace(/[✱*]/g, ' ').replace(/\s+/g, ' ').trim();
  // Question text is the first meaningful line; later lines are hints, errors, widget text.
  const firstLine = s => {
    const lines = (s || '').split('\n').map(clean).filter(Boolean);
    if (!lines.length) return '';
    return lines[0].length >= 3 || lines.length === 1 ? lines[0] : lines.slice(0, 2).join(' ');
  };
  const isVisible = el => {
    const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
  };
  const reqMark = s => /[✱*]\s*$/.test((s || '').trim()) || /\(required\)/i.test(s || '');
  // Visible text of a node, skipping form controls and hidden hint/error elements.
  // Text from different elements goes on separate lines, so firstLine() gets the question.
  const SKIP = 'input, select, textarea, option, button, svg, [role=listbox], [aria-hidden=true]';
  const textWithout = (node) => {
    const parts = [];
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    let lastParent = null;
    for (let t = walker.nextNode(); t; t = walker.nextNode()) {
      const p = t.parentElement;
      if (!p || p.closest(SKIP)) continue;
      if (p.checkVisibility && !p.checkVisibility()) continue;
      const s = t.textContent.replace(/\s+/g, ' ').trim();
      if (!s) continue;
      parts.push((lastParent && lastParent !== p ? '\n' : ' ') + s);
      lastParent = p;
    }
    return parts.join('').trim();
  };
  // Styled radios/checkboxes hide the real input (even with aria-hidden) and show a wrapper instead:
  // Workable a [role=radio] box, Jobvite the <label> around an icon.
  const isOption = c => c.type === 'radio' || c.type === 'checkbox';
  const isStyledOption = c => {
    const w = isOption(c) && c.closest('[role=radio], [role=checkbox]');
    return !!w && isVisible(w);
  };
  const isOptionVisible = c => {
    const l = c.closest('label');
    return isVisible(c) || isStyledOption(c) || (!!l && isVisible(l));
  };
  const isControl = c => {
    if (c.hasAttribute('data-aa-skip')) return false;  // part of a widget the site adapter handles
    const t = (c.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password'].includes(t)) return false;  // passwords: never read or saved
    if (/recaptcha|captcha/i.test((c.name || '') + (c.id || '') + (c.className || ''))) return false;
    if (c.getAttribute('aria-hidden') === 'true') return isStyledOption(c);
    return true;
  };
  const GENERIC = /^(attach|upload|browse|choose file|select|select\.\.\.|drop files here|enter manually|dropbox|google drive)$/i;

  let lastLabelEl = null;
  const labelRequired = (lab) => !!lab && (
    /required/i.test(lab.className || '') || !!lab.querySelector('[class*=required], [class*=Required]') ||
    /\*/.test(getComputedStyle(lab, '::after').content || '') || /\*/.test(getComputedStyle(lab, '::before').content || ''));

  function containerLabel(el, members) {
    let node = el.parentElement;
    for (let i = 0; i < 7 && node && node !== document.body; i++, node = node.parentElement) {
      const others = Array.from(node.querySelectorAll('input, textarea, select'))
        .filter(c => isControl(c) && !members.includes(c));
      if (others.length) break;
      const cands = node.querySelectorAll('label, legend, [class*=label], [class*=Label], [class*=question], [class*=title], h3, h4');
      for (const lab of cands) {
        if (members.some(m => lab.contains(m))) continue;
        const t = clean(textWithout(lab));
        if (t && !GENERIC.test(t) && !members.some(m => clean(optLabel(m)) === t)) { lastLabelEl = lab; return textWithout(lab); }
      }
    }
    return '';
  }

  function optLabel(el) {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return textWithout(l); }
    const l = el.closest('label'); if (l) return textWithout(l);
    const sib = el.nextElementSibling; if (sib) return sib.innerText || '';
    return el.value || '';
  }

  function labelFor(el) {
    let raw = '';
    lastLabelEl = null;
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) { raw = textWithout(l); lastLabelEl = l; } }
    if (!clean(raw) && el.getAttribute('aria-labelledby'))
      raw = el.getAttribute('aria-labelledby').split(/\s+/).map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
    if (!clean(raw) && el.getAttribute('aria-label')) raw = el.getAttribute('aria-label');
    if (!clean(raw)) { const l = el.closest('label'); if (l) raw = textWithout(l); }
    if (!clean(raw) || GENERIC.test(clean(raw))) raw = containerLabel(el, [el]) || raw;
    if (!clean(raw) && el.placeholder) raw = el.placeholder;
    return raw;
  }

  const fields = [];
  let n = 0;
  const mark = (el, id, opt) => { el.setAttribute('data-aa', id); if (opt !== undefined) el.setAttribute('data-aa-opt', String(opt)); };
  const all = Array.from(document.querySelectorAll('input, textarea, select')).filter(isControl);
  const groups = new Map();

  // Month + Year dropdown pairs (Ashby education Start/End Date): one question, two selects.
  const optTexts = s => Array.from(s.options).map(o => o.text.trim());
  const isMonthSel = s => s.tagName === 'SELECT' &&
    optTexts(s).filter(t => /^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)/i.test(t)).length >= 12;
  const isYearSel = s => s.tagName === 'SELECT' && optTexts(s).filter(t => /^\d{4}$/.test(t)).length >= 5;
  const pairs = [], paired = new Set();
  for (const m of all.filter(isMonthSel)) {
    let node = m.parentElement;
    for (let i = 0; i < 3 && node; i++, node = node.parentElement) {
      const sels = Array.from(node.querySelectorAll('select')).filter(isControl);
      if (sels.length > 2) break;
      const y = sels.find(s => s !== m && !paired.has(s) && isYearSel(s));
      if (y) { pairs.push([m, y]); paired.add(m); paired.add(y); break; }
    }
  }

  for (const el of all) {
    if (paired.has(el)) continue;
    const t = (el.type || '').toLowerCase();
    // Ashby names each checkbox of a multi-select after its option; its id says which question it belongs to.
    // Workable numbers each checkbox separately too, inside a named role=group.
    const box = t === 'checkbox' && el.closest('[role=group][aria-labelledby]');
    const boxed = box && box.querySelectorAll('input[type=checkbox]').length > 1;
    const groupKey = boxed ? 'group:' + box.getAttribute('aria-labelledby') : (el.id && /-labeled-(checkbox|radio)-\d+$/.test(el.id)) ? el.id.replace(/-labeled-(checkbox|radio)-\d+$/, '') : el.name;
    if ((t === 'radio' || t === 'checkbox') && groupKey) {
      if (!groups.has(groupKey)) groups.set(groupKey, []);
      groups.get(groupKey).push(el);
      continue;
    }
    if (t === 'checkbox') { groups.set('__single_' + (n++), [el]); continue; }
    const visible = isVisible(el);
    if (t !== 'file' && !visible) continue;
    const id = prefix + (n++);
    mark(el, id);
    const raw = labelFor(el);
    let kind = el.tagName === 'TEXTAREA' ? 'textarea' : el.tagName === 'SELECT' ? 'select' : t === 'file' ? 'file' : 'text';
    if (el.getAttribute('role') === 'combobox') kind = 'combobox';
    if (t === 'date' || (kind === 'text' && (/date/i.test(el.className || '') || el.closest('.react-datepicker-wrapper') ||
        /^(pick (a )?date|mm\/dd\/yyyy|dd\/mm\/yyyy|yyyy-mm-dd)/i.test(el.placeholder || '')))) kind = 'date';
    const f = { aa: id, kind, label: firstLine(raw), required: !!(el.required || el.getAttribute('aria-required') === 'true' || reqMark(raw) || labelRequired(lastLabelEl)),
                name: el.name || null, id: el.id || null, options: [], multiple: !!el.multiple };
    if (kind === 'select') f.options = Array.from(el.options).filter(o => o.value !== '' && !/^select/i.test(o.text.trim())).map(o => clean(o.text));
    fields.push(f);
  }

  for (const [m, y] of pairs) {
    if (!isVisible(m) && !isVisible(y) && !isVisible(m.parentElement)) continue;
    const id = prefix + (n++);
    mark(m, id, 0); mark(y, id, 1);
    // The label usually points at the wrapper around both selects (label[for=wrapper id]).
    let raw = '', labEl = null;
    for (let node = m.parentElement, i = 0; i < 5 && node && !raw; i++, node = node.parentElement) {
      if (node.id) { const l = document.querySelector(`label[for="${CSS.escape(node.id)}"]`); if (l) { labEl = l; raw = textWithout(l); } }
    }
    if (!clean(raw)) { lastLabelEl = null; raw = containerLabel(m, [m, y]); labEl = lastLabelEl; }
    let label = firstLine(raw);
    // "Start Date" inside "Education History" -> "Education History: Start Date" (not "when can you start").
    const entry = m.closest('[data-field-path], fieldset');
    const head = entry && entry.querySelector('label, legend, [class*=question-title]');
    const section = head ? firstLine(textWithout(head)) : '';
    if (section && label && section !== label && !label.toLowerCase().includes(section.toLowerCase())) label = section + ': ' + label;
    fields.push({ aa: id, kind: 'monthyear', label, required: !!(m.required || reqMark(raw) || labelRequired(labEl)),
                  name: m.name || null, id: (labEl && labEl.htmlFor) || null, options: [], multiple: false });
  }

  for (const [name, members] of groups) {
    const id = prefix + (n++);
    const visibleMembers = members.filter(isVisible);
    // Ashby yes/no: a hidden checkbox next to "Yes" / "No" buttons.
    if (members.length === 1 && !visibleMembers.length) {
      let node = members[0].parentElement, buttons = [];
      for (let i = 0; i < 4 && node; i++, node = node.parentElement) {
        buttons = Array.from(node.querySelectorAll('button')).filter(b => /^(yes|no)$/i.test(clean(b.innerText)));
        if (buttons.length >= 2) break;
      }
      if (buttons.length >= 2) {
        mark(members[0], id);
        buttons.forEach((b, i) => mark(b, id, i));
        lastLabelEl = null;
        const raw = containerLabel(members[0], [members[0], ...buttons]);
        fields.push({ aa: id, kind: 'yesno', label: firstLine(raw), required: reqMark(raw) || labelRequired(lastLabelEl), name: members[0].name || null,
                      id: members[0].id || null, options: buttons.map(b => clean(b.innerText)), multiple: false });
        continue;
      }
    }
    if (!members.some(isOptionVisible)) continue;
    members.forEach((m, i) => { m.removeAttribute('data-aa-opt'); mark(m, id, members.length > 1 ? i : undefined); });
    const isRadio = members[0].type === 'radio';
    if (members.length === 1) {
      const raw = optLabel(members[0]) || labelFor(members[0]);
      fields.push({ aa: id, kind: 'checkbox', label: firstLine(raw), required: !!members[0].required || reqMark(raw),
                    name: members[0].name || null, id: members[0].id || null, options: [], multiple: false });
      continue;
    }
    lastLabelEl = null;
    // A radiogroup that names its own question (Workable) beats guessing from nearby text.
    const group = members[0].closest('[role=radiogroup][aria-labelledby], [role=group][aria-labelledby]');
    const named = group && members.every(m => group.contains(m)) ? group.getAttribute('aria-labelledby').split(/\s+/)
      .map(i => (document.getElementById(i) || {}).innerText || '').join(' ') : '';
    const raw = clean(named) ? named : containerLabel(members[0], members);
    fields.push({ aa: id, kind: isRadio ? 'radio' : 'checkboxes', label: firstLine(raw),
                  required: members.some(m => m.required || m.getAttribute('aria-required') === 'true') || reqMark(raw) || labelRequired(lastLabelEl), name, id: null,
                  options: members.map(m => clean(optLabel(m))), multiple: !isRadio });
  }
  return fields;
}
"""

READ_JS = r"""
() => {
  if (window.__aaRetag) window.__aaRetag();  // Workday rebuilds fields once filled, losing our tags
  const out = {}, monthYear = {}, dateParts = {};
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  for (const el of document.querySelectorAll('[data-aa]')) {
    const id = el.getAttribute('data-aa');
    const opt = el.getAttribute('data-aa-opt');
    const t = (el.type || '').toLowerCase();
    const kind = el.getAttribute('data-aa-kind');
    if (kind === 'listbox') { const v = clean(el.innerText); out[id] = /^select one\b/i.test(v) ? '' : v; continue; }
    if (kind === 'prompt') {
      const box = el.closest('[data-automation-id=multiSelectContainer], [data-automation-id^=formField]');
      out[id] = box ? Array.from(box.querySelectorAll('[data-automation-id=selectedItem]')).map(s => clean(s.innerText)).filter(Boolean).join(' | ') : '';
      continue;
    }
    if (kind === 'dateparts') { (dateParts[id] = dateParts[id] || {})[el.getAttribute('data-aa-part')] = clean(el.value); continue; }
    if (opt !== null && el.tagName === 'SELECT') {  // month/year pair -> "March 2023"
      (monthYear[id] = monthYear[id] || ['', ''])[+opt] = el.value !== '' ? clean(el.options[el.selectedIndex].text) : '';
      continue;
    }
    if (opt !== null) {
      const on = el.tagName === 'BUTTON' ? (el.getAttribute('aria-pressed') === 'true' || /active|selected/i.test(el.className))
                                         : el.checked;
      if (!(id in out)) out[id] = [];
      if (on) {
        let lab = '';
        if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) lab = l.innerText; }
        if (!lab) { const l = el.closest('label'); lab = l ? l.innerText : (el.innerText || el.value); }
        out[id].push(clean(lab));
      }
      continue;
    }
    if (t === 'file') { out[id] = el.files && el.files.length ? '[file]' : ''; continue; }
    if (t === 'checkbox' && !(id in out)) { out[id] = el.checked ? 'Yes' : ''; continue; }
    if (el.tagName === 'SELECT') { out[id] = el.selectedIndex > 0 ? clean(el.options[el.selectedIndex].text) : ''; continue; }
    if (el.getAttribute('role') === 'combobox') {
      let node = el.parentElement, val = '';
      for (let i = 0; i < 4 && node && !val; i++, node = node.parentElement) {
        const sv = node.querySelectorAll('[class*=single-value], [class*=singleValue], [class*=multi-value__label], [class*=multiValue]');
        if (sv.length) val = Array.from(sv).map(s => clean(s.innerText)).join(' | ');
      }
      out[id] = val || el.value || '';
      continue;
    }
    if (!(id in out)) out[id] = el.value || '';
  }
  for (const [id, parts] of Object.entries(monthYear)) out[id] = parts.filter(Boolean).join(' ');
  for (const [id, p] of Object.entries(dateParts)) out[id] = [p.month, p.day, p.year].filter(Boolean).join('/');
  return out;
}
"""


_scans = itertools.count(1)


def tag_prefix(what: str) -> str:
    """Field tags are never reused: with the same numbers on every page of a form, one page's values were
    read as another page's answers ("Prefix: Mr." got saved as the email)."""
    return f"{what}-{next(_scans)}-"


def scan(page) -> list[Field]:
    """Scan the main page and same-origin iframes (some boards embed the form in an iframe)."""
    fields: list[Field] = []
    for i, frame in enumerate(page.frames):
        if i and ("captcha" in frame.url or frame.url in ("about:blank", "")):
            continue
        try:
            raw = frame.evaluate(SCAN_JS, tag_prefix(f"aa{i}"))
        except Exception:
            continue
        for r in raw:
            fields.append(Field(frame=i, **r))
    # Some boards have a "upload to autofill" box separate from the real resume field; don't touch it.
    # Honeypots ("for robots only, leave blank") flag you as a bot if filled.
    return [f for f in fields if (f.label or f.kind == "file") and "autofill" not in f.label.lower()
            and not HONEYPOT_RE.search(f.label)]


HONEYPOT_RE = re.compile(r"robots? only|if you(?:'| a)re (?:a )?human|leave (?:this )?(?:field )?(?:blank|empty)"
                         r"|do not (?:fill|enter|complete) (?:this|if)", re.I)


def read_values(page) -> dict[str, object]:
    values: dict[str, object] = {}
    for frame in page.frames:
        try:
            values.update(frame.evaluate(READ_JS))
        except Exception:
            pass
    return values


# Long lists only build the rows in view (Workday), so read them by scrolling from top to bottom.
# With a target: stop with that row in view instead.
SCROLL_JS = r"""
async (target) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const rows = () => {
    const find = s => [...document.querySelectorAll(s)].filter(e => vis(e) && !e.closest('[data-automation-id=multiSelectContainer], [data-automation-id=selectedItem]'));
    const own = find('[data-automation-id=promptOption]');
    return own.length ? own : find('[role=option]');
  };
  const text = e => (e.innerText || '').trim();
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  let first = rows()[0], box = null;
  for (let n = first && first.parentElement; n && n !== document.body && n !== document.documentElement; n = n.parentElement)
    if (n.scrollHeight > n.clientHeight + 4 && /auto|scroll/.test(getComputedStyle(n).overflowY)) { box = n; break; }
  const seen = new Set(), t0 = Date.now();
  if (box && box.scrollTop) { box.scrollTop = 0; await sleep(120); }
  while (true) {
    for (const e of rows()) {
      const t = text(e);
      if (target !== null && t === target) { e.scrollIntoView({ block: 'nearest' }); await sleep(80); return [t]; }
      if (t) seen.add(t);
    }
    if (!box || Date.now() - t0 > 30000 || seen.size > 5000) break;
    const at = box.scrollTop, size = box.scrollHeight;
    box.scrollTop = at + Math.max(40, box.clientHeight * 0.8);
    await sleep(60);
    if (box.scrollTop <= at + 1) {  // the bottom, unless more rows are still loading
      for (let i = 0; i < 6 && box.scrollHeight <= size; i++) await sleep(100);
      if (box.scrollHeight <= size) break;
    }
  }
  return target === null ? [...seen] : [];
}
"""


def all_options(frame) -> list[str]:
    """Every option of the open list, including the ones you'd have to scroll to."""
    return frame.evaluate(SCROLL_JS, None)


def show_option(frame, text: str) -> bool:
    """Scroll the open list until this option is on screen."""
    return bool(frame.evaluate(SCROLL_JS, text))


def load_combobox_options(page, f: Field) -> None:
    """Custom dropdowns only render their options when opened."""
    if f.options:
        return
    frame = page.frames[f.frame]
    loc = frame.locator(f'[data-aa="{f.aa}"]').first
    try:
        if f.kind == "listbox" and not re.match(r"select one\b", loc.inner_text().strip(), re.I):
            return  # already answered
        loc.click(timeout=3000)
        frame.wait_for_timeout(400)
        f.options = _open_options(frame, loc)[:400]
        if f.kind == "listbox" and f.options:
            f.options = list(dict.fromkeys([*f.options, *all_options(frame)]))
        f.options = [o for o in f.options if f.kind != "listbox" or not re.match(r"select one\b", o, re.I)]
        loc.press("Escape")
    except Exception:
        pass


def open_list(frame, loc):
    """The options of the list this combobox has open (not some other widget's list), as a locator."""
    lb = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns")
    if lb:
        opts = frame.locator(f'[id="{lb}"] [role="option"]')
        if opts.count():
            return opts
    # react-select renders the menu next to the input, inside the same control container. Only options on
    # show count: Greenhouse's phone field keeps its closed list of country codes ("Afghanistan+93") in the
    # page, and "Location (City)", which has no options until you type, was offering those.
    shown = '[role="option"]:visible'
    return loc.locator("xpath=ancestor::*").filter(has=frame.locator(shown)).last.locator(shown)


def _open_options(frame, loc) -> list[str]:
    return [t.strip() for t in open_list(frame, loc).all_inner_texts() if t.strip()]


# ---------------------------------------------------------------------------
# Greenhouse: use the public question list
# ---------------------------------------------------------------------------


def greenhouse_questions(slug: str, job_id: str) -> dict[str, dict]:
    """field name/id -> {label, required, options, multiple} from the job board API."""
    try:
        r = httpx.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}",
                      params={"questions": "true"}, headers={"User-Agent": USER_AGENT}, timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for q in data.get("questions") or []:
        for f in q.get("fields") or []:
            out[f["name"]] = {
                "label": q.get("label", ""),
                "required": bool(q.get("required")),
                "options": [v["label"] for v in f.get("values") or []],
                "multiple": f.get("type") == "multi_value_multi_select",
            }
    for q in (data.get("demographic_questions") or {}).get("questions") or []:
        out[str(q.get("id"))] = {
            "label": q.get("label", ""),
            "required": bool(q.get("required")),
            "options": [o.get("label", "") for o in q.get("answer_options") or []],
            "multiple": q.get("type") == "multi_value_multi_select",
        }
    for c in data.get("compliance") or []:
        for q in c.get("questions") or []:
            for f in q.get("fields") or []:
                out.setdefault(f["name"], {
                    "label": q.get("label", ""),
                    "required": bool(q.get("required")),
                    "options": [v["label"] for v in f.get("values") or []],
                    "multiple": False,
                })
    return out


def enrich_greenhouse(fields: list[Field], questions: dict[str, dict]) -> None:
    for f in fields:
        q = questions.get(f.id or "") or questions.get(f.name or "")
        if not q:
            continue
        if q["label"]:
            f.label = q["label"]
        f.required = f.required or q["required"]
        if q["options"] and not f.options:
            f.options = q["options"]
        f.multiple = f.multiple or q["multiple"]
