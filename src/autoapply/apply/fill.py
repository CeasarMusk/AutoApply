"""Put answers into form fields. Never clicks submit."""

from __future__ import annotations

import re

from .answers import _canon, match_option, normalize, similarity, to_iso_date
from .scan import Field, _open_options, all_options, open_list, show_option


class FillError(RuntimeError):
    pass


class NoMatch(FillError):
    """A search found no exact match. `options`: what it did find, for the user to choose from."""

    def __init__(self, msg: str, options: list[str]):
        super().__init__(msg)
        self.options = options


def _loc(page, f: Field, opt: int | None = None):
    frame = page.frames[f.frame]
    if f.kind in ("listbox", "prompt") and f.id:
        return frame, frame.locator(f'[id="{f.id}"]').first  # rebuilt after every pick; the id is what stays
    frame.evaluate("() => window.__aaRetag && window.__aaRetag()")
    sel = f'[data-aa="{f.aa}"]' + (f'[data-aa-opt="{opt}"]' if opt is not None else ":not([data-aa-opt])")
    return frame, frame.locator(sel).first


def _as_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def fill(page, f: Field, value) -> list[str]:
    """Fill one field. Returns the items of a multi-item answer (skills) the site doesn't offer. value: text, option text(s), file path, or 'Yes'/'No' for a checkbox."""
    frame, loc = _loc(page, f)
    missed: list[str] = []
    try:
        if f.kind == "file":
            loc.set_input_files(str(value), timeout=10_000)
        elif f.kind in ("text", "textarea"):
            if f.kind == "text" and _is_place(f):
                _type_place(frame, loc, str(value))
            else:
                loc.fill(str(value), timeout=5_000)
        elif f.kind == "select":
            idx = match_option(str(value), f.options)
            if idx is None:
                raise FillError(f"'{value}' isn't one of the options")
            loc.select_option(label=f.options[idx], timeout=5_000)
        elif f.kind == "date":
            iso = str(value)
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
                raise FillError(f"'{value}' isn't a date")
            native = (loc.get_attribute("type") or "") == "date"
            loc.fill(iso if native else f"{iso[5:7]}/{iso[8:10]}/{iso[:4]}", timeout=5_000)
            if not native:
                loc.press("Tab")  # close the calendar; never Enter, which could submit the form
        elif f.kind == "monthyear":
            iso = to_iso_date(value)
            if not iso:
                raise FillError(f"'{value}' isn't a date")
            _, month = _loc(page, f, 0)
            _, year = _loc(page, f, 1)
            _select_index(month, MONTH_JS, int(iso[5:7]), "month")
            _select_index(year, YEAR_JS, iso[:4], "year")
        elif f.kind == "listbox":
            _listbox_pick(frame, loc, str(value))
        elif f.kind == "prompt":
            values = _as_list(value)
            for v in values:
                try:
                    _prompt_pick(frame, loc, v, loose=not f.entry, browse=not f.multiple, enter=f.entry == "skills")
                except NoMatch:
                    if not f.multiple:
                        raise
                    # "TypeScript/JavaScript" is two skills there; "TCP/IP" is one
                    parts = [x.strip() for x in v.split("/")]
                    if len(parts) < 2 or min(map(len, parts)) < 3:
                        missed.append(v)
                        continue
                    for part in parts:
                        try:
                            _prompt_pick(frame, loc, part, browse=False, enter=f.entry == "skills")
                        except NoMatch:
                            missed.append(part)
            if values and not _picked(loc):
                raise FillError("none of these are in the site's list")
        elif f.kind == "dateparts":
            _fill_date_parts(frame, f, str(value))
        elif f.kind == "combobox" and not f.options and _is_place(f):
            # location search boxes (e.g. Ashby, Greenhouse): options appear as you type
            if not _type_place(frame, loc, str(value)):
                raise FillError(f"no suggestion for '{value}'")
        elif f.kind == "combobox":
            for v in _as_list(value):
                _combobox_pick(frame, loc, v)
        elif f.kind in ("radio", "checkboxes", "yesno"):
            for v in _as_list(value):
                idx = match_option(v, f.options)
                if idx is None:
                    raise FillError(f"'{v}' isn't one of the options")
                _, opt = _loc(page, f, idx)
                if f.kind == "yesno":
                    opt.click(timeout=5_000)
                else:
                    _check(opt)
        elif f.kind == "checkbox":
            if str(value).strip().lower() in ("yes", "true", "1", "checked", "y"):
                _check(loc)
        else:
            raise FillError(f"don't know how to fill a {f.kind}")
    except FillError:
        raise
    except Exception as e:
        raise FillError(str(e).splitlines()[0][:160]) from e
    return missed


def _check(loc) -> None:
    """Tick a radio/checkbox. Styled ones hide the real input behind a [role=radio] box (Workable) or
    its <label> (Jobvite), and may only update after a re-render: click what's visible, then wait.
    Never force a click: it would land on whatever covers the option, such as a cookie banner."""
    if loc.is_checked():
        return
    wrapper = loc.locator("xpath=ancestor::*[@role='radio' or @role='checkbox'][1]")
    for target in (wrapper, loc, loc.locator("xpath=ancestor::label[1]"), None):
        try:
            if target is None:
                loc.evaluate("el => el.click()")  # covered or invisible: click it from the page
            elif not target.count() or not target.is_visible():
                continue
            else:
                target.click(timeout=2_000)
        except Exception:
            continue
        for _ in range(10):
            if loc.is_checked():
                return
            loc.page.wait_for_timeout(100)
    raise FillError("couldn't tick it")


MONTH_JS = r"""(el, m) => {
  const names = ['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'];
  return Array.from(el.options).findIndex(o => o.value !== '' &&
    (names.indexOf(o.text.trim().toLowerCase().slice(0, 3)) + 1 === m || Number(o.value) === m && !/[a-z]/i.test(o.text)));
}"""
YEAR_JS = "(el, y) => Array.from(el.options).findIndex(o => o.text.trim() === y)"


def _select_index(loc, js: str, want, what: str) -> None:
    idx = loc.evaluate(js, want)
    if idx is None or idx < 0:
        raise FillError(f"no {what} option for {want}")
    loc.select_option(index=idx, timeout=5_000)


def _combobox_pick(frame, loc, value: str) -> None:
    """Open a searchable dropdown, type to filter, click the matching option."""
    loc.click(timeout=5_000)
    loc.fill("")
    loc.type(value[:30], delay=15)
    frame.wait_for_timeout(500)
    options = _open_options(frame, loc)
    idx = match_option(value, options)
    if idx is None:
        # Filtering may hide the right option (e.g. typed "Yes" vs "Yes, I am…"); clear and look again.
        loc.fill("")
        frame.wait_for_timeout(300)
        options = _open_options(frame, loc)
        idx = match_option(value, options)
    if idx is None:
        loc.press("Escape")
        raise FillError(f"no option matching '{value}'")
    open_list(frame, loc).nth(idx).click(timeout=5_000)
    frame.wait_for_timeout(150)


def _listbox_pick(frame, loc, value: str) -> None:
    """A button that opens a list (Workday)."""
    loc.click(timeout=5_000)
    options: list[str] = []
    for _ in range(12):
        frame.wait_for_timeout(250)
        options = _open_options(frame, loc)
        if options:
            options = list(dict.fromkeys([*options, *all_options(frame)]))
            break
    idx = match_option(value, options)
    if idx is None:
        loc.press("Escape")
        raise FillError(f"no option matching '{value}'")
    show_option(frame, options[idx])
    # by text: _open_options leaves out blank options, so positions can differ
    open_list(frame, loc).filter(has_text=re.compile(rf"^\s*{re.escape(options[idx])}\s*$")).first.click(timeout=5_000)
    frame.wait_for_timeout(150)


def exact_option(value: str, options: list[str], loose: bool = False) -> int | None:
    """Like match_option but never "close enough": search results are full of near misses, and
    "University of Texas at Dallas" is not "University of Texas at Austin", nor "Java Servlets" "Java".
    loose: also take the only option containing the answer (for questions that aren't resume facts)."""
    def canon(s: str) -> str:
        return _canon(re.sub(r"\(\+[\d\s-]+\)", " ", s))  # "United States of America (+1)"

    want, have = canon(value), [canon(o) for o in options]
    if not want:
        return None
    if want in have:
        return have.index(want)
    bare = [_canon(re.sub(r"\([^)]*\)", " ", o)) for o in options]  # "Python (Programming Language)"
    if bare.count(want) == 1:
        return bare.index(want)
    hits = {o: i for i, o in reversed(list(enumerate(have))) if f" {want} " in f" {o} "} if loose else {}
    return next(iter(hits.values())) if len(hits) == 1 else None


# Results show in a popup; picked items reuse the same markup inside the field, so leave those out.
_POPUP = ':not([data-automation-id="multiSelectContainer"] *):not([data-automation-id="selectedItem"] *):visible'
PROMPT_BOX = "xpath=ancestor::*[@data-automation-id='multiSelectContainer'][1]"


def _prompt_results(frame):
    """(locator, texts) of the search results on show."""
    loc = frame.locator(f'[data-automation-id="promptOption"]{_POPUP}')
    if not loc.count():
        loc = frame.locator(f'[role="option"]{_POPUP}')
    return loc, [t.strip() for t in loc.all_inner_texts()]


def _picked(loc) -> list[str]:
    return [t.strip() for t in loc.locator(PROMPT_BOX).locator('[data-automation-id="selectedItem"]').all_inner_texts()]


def _close_prompt(loc) -> None:
    try:
        loc.fill("", timeout=2_000)
        loc.press("Escape", timeout=2_000)
        loc.blur(timeout=2_000)
    except Exception:
        pass


trace: list[dict] | None = None  # set by --save-markup: how each search box behaved (never what was typed)

SHAPE_JS = r"""() => {
  const o = [...document.querySelectorAll('[data-automation-id=promptOption], [role=option]')]
    .find(e => e.getBoundingClientRect().height > 0 && !e.closest('[data-automation-id=multiSelectContainer]'));
  if (!o) return '';
  let n = o; for (let i = 0; i < 4 && n.parentElement && n.parentElement !== document.body; i++) n = n.parentElement;
  const c = n.cloneNode(true);
  [...c.children].slice(2).forEach(e => e.remove());
  const w = document.createTreeWalker(c, NodeFilter.SHOW_TEXT); while (w.nextNode()) w.currentNode.data = 'TEXT';
  for (const e of [c, ...c.querySelectorAll('*')]) for (const a of ['title', 'aria-label', 'data-automation-label', 'value', 'style']) e.removeAttribute(a);
  return c.outerHTML.slice(0, 3000);
}"""


class _Requests:
    """The page's own background requests, to know when a search has really finished."""

    def __init__(self, page):
        self.page, self.open, self.started = page, set(), 0

    def _start(self, r):
        if r.resource_type in ("xhr", "fetch"):
            self.open.add(r)
            self.started += 1

    def _end(self, r):
        self.open.discard(r)

    def __enter__(self):
        self.page.on("request", self._start)
        self.page.on("requestfinished", self._end)
        self.page.on("requestfailed", self._end)
        return self

    def __exit__(self, *_):
        self.page.remove_listener("request", self._start)
        self.page.remove_listener("requestfinished", self._end)
        self.page.remove_listener("requestfailed", self._end)


def _icons(loc) -> list[str]:
    icons = loc.locator(PROMPT_BOX).locator('[data-uxi-widget-type="selectinputicon"], [data-automation-id^="prompt"][data-automation-id$="Icon"], '
                                            '[data-automation-id$="SearchButton"]')
    return icons.evaluate_all("es => es.map(e => e.getAttribute('data-automation-id'))")


def _click_icon(loc, name: str) -> None:
    icon = loc.locator(PROMPT_BOX).locator(f'[data-automation-id="{name}"]').first
    try:
        icon.click(timeout=1_500)
    except Exception:
        icon.evaluate("e => e.click()")  # covered by its own popup


def _nothing_found(frame) -> bool:
    return frame.get_by_text(re.compile(r"^\s*no (items|results|matches)\b", re.I)).locator("visible=true").count() > 0


ENTER_OK_JS = r"""e => e === document.activeElement && e.tagName === 'INPUT' && !e.form && !e.closest('form')
  && !!e.closest('[data-automation-id="formField-skills"] [data-automation-id="multiSelectContainer"]')"""


def _enter_to_search(loc) -> None:
    """Workday's Skills box only searches on Enter. This is the one place AutoApply presses it, and only
    with the cursor in that box and no surrounding <form>, where Enter could submit something."""
    if not loc.evaluate(ENTER_OK_JS):
        raise FillError("search for these yourself: pressing Enter here might submit the form")
    loc.press("Enter", timeout=2_000)


def _wait_for_results(frame, requests: _Requests, stale: list[str], value: str,
                      done=lambda: False) -> tuple[bool, list[str]]:
    """Wait until a search has answered, however long the site takes. (did it answer?, rows on screen)

    Rows from the previous search stay up until the new ones arrive, so having rows isn't enough: the
    site's requests must be done, and the rows must have changed and stopped changing. The same goes for
    "No Items.", which Skills shows before it has searched at all. done: stop early (it picked by itself)."""
    was_empty = _nothing_found(frame)
    step, waited, quiet, stable = 100, 0, 0, 0
    last: list[str] = stale
    while waited < 15_000:
        frame.wait_for_timeout(step)
        waited += step
        quiet = 0 if requests.open else quiet + step
        if done():
            return True, []
        texts = _prompt_results(frame)[1]
        stable = stable + step if texts == last else 0
        last = texts
        if quiet < 400 or stable < 300:
            continue
        if exact_option(value, texts) is not None:
            return True, texts
        if _nothing_found(frame) and (requests.started or not was_empty):
            return True, []
        if texts and texts != stale and (requests.started or stable >= 1_200):
            return True, texts
        # Nothing new. Allow for a slow start, and for drawing the rows after the answer came in.
        if quiet >= (3_000 if requests.started or texts else 6_000):
            break
    return False, last


def _remove_picked(frame, loc, items: list[str]) -> None:
    for text in items:
        item = loc.locator(PROMPT_BOX).locator('[data-automation-id="selectedItem"]').filter(has_text=text).first
        try:
            item.locator('[data-automation-id="DELETE_charm"]').first.click(timeout=2_000)
            frame.wait_for_timeout(300)
        except Exception:
            pass
    left = [t for t in items if t in _picked(loc)]
    if left:
        raise FillError(f"the site added “{left[0]}” by itself, which isn't on your resume: remove it")


def _click_result(frame, loc, target: str, before: list[str]) -> None:
    """Pick a result, wherever it is in the list. NoMatch with its sub-list if it was only a category."""
    if not show_option(frame, target):
        raise FillError(f"“{target}” disappeared from the list")
    results, texts = _prompt_results(frame)
    results.nth(texts.index(target)).click(timeout=5_000)
    for _ in range(12):
        frame.wait_for_timeout(200)
        if _picked(loc) != before:
            _close_prompt(loc)
            return
    inner = [t for t in all_options(frame) if t != target]
    _close_prompt(loc)
    frame.wait_for_timeout(400)
    if _picked(loc) != before:  # some boxes only show the pick once the list closes
        return
    raise NoMatch(f"“{target}” has more choices under it", inner)


def _prompt_pick(frame, loc, value: str, loose: bool = False, browse: bool = True, enter: bool = False) -> None:
    """A search box whose results must be picked (Workday). Most search when their search icon is
    clicked; Skills only on Enter (enter=True). Raises NoMatch with the options if none fits.
    browse: if the search finds nothing, go through the box's whole list too."""
    before = _picked(loc)
    if exact_option(value, before) is not None:
        return
    info: dict = {"outcome": "error"}
    if trace is not None:
        trace.append(info)
    with _Requests(frame.page) as requests:
        loc.click(timeout=5_000)
        if "clearSearchButton" in _icons(loc):
            _click_icon(loc, "clearSearchButton")  # left over from the previous search
        loc.fill("", timeout=5_000)
        frame.wait_for_timeout(200)
        stale = _prompt_results(frame)[1]
        info["icons_before"] = _icons(loc)
        requests.started = 0
        loc.press_sequentially(value[:60], delay=20)
        frame.wait_for_timeout(200)
        info["icons_typed"] = icons = _icons(loc)
        if enter:
            if loc.input_value() != value[:60]:  # the last search's text was still there
                loc.press("ControlOrMeta+a")
                loc.press_sequentially(value[:60], delay=20)
            stale = _prompt_results(frame)[1]
            requests.started = 0
            _enter_to_search(loc)
            info["enter"] = True
        for name in () if enter else ("promptSearchButton", "promptIcon"):
            if name in icons and not requests.started:
                _click_icon(loc, name)
                info["clicked"] = name
                break
        answered, texts = _wait_for_results(frame, requests, stale, value, lambda: enter and _picked(loc) != before)
        if enter and _picked(loc) != before:  # Enter can take a lone result by itself: keep only a real match
            added = [t for t in _picked(loc) if t not in before]
            _close_prompt(loc)
            if exact_option(value, added) is not None:
                info["outcome"] = "picked on enter"
                return
            info["outcome"] = "wrong pick on enter"
            _remove_picked(frame, loc, added)
            raise NoMatch(f"no exact match for “{value[:60]}”", added)
        info.update(answered=answered, requests=requests.started, still_loading=len(requests.open), rows=len(texts),
                    icons_after=_icons(loc))
        if trace is not None:
            info["row_markup"] = frame.evaluate(SHAPE_JS)
        idx = exact_option(value, texts)
        options = texts
        if idx is None:  # not in view: go through everything it lists, scrolling
            options = _real_options(all_options(frame)) if texts else []
            idx = exact_option(value, options, loose)
        if idx is None and browse and (answered or not options):  # else that was the whole list
            found, shown = options, texts
            if "clearSearchButton" in _icons(loc):
                _click_icon(loc, "clearSearchButton")
            loc.fill("", timeout=5_000)
            if "promptIcon" in _icons(loc):
                _click_icon(loc, "promptIcon")
            else:
                loc.click(timeout=5_000)
            requests.started = 0
            _wait_for_results(frame, requests, shown, value)
            options = _real_options(all_options(frame))
            idx = exact_option(value, options, loose)
            if idx is None:
                options = list(dict.fromkeys([*found, *options]))  # what the search found comes first
        info["options"] = len(options)
        if idx is not None:
            info["outcome"] = "clicked, not registered"
            _click_result(frame, loc, options[idx], before)
            info["outcome"] = "picked"
            return
        info["outcome"] = "no match"
        _close_prompt(loc)
        raise NoMatch(f"no exact match for “{value[:60]}”", options)


def _real_options(texts: list[str]) -> list[str]:
    return [t for t in texts if not re.match(r"no (items|results|matches)", t, re.I)]


def _fill_date_parts(frame, f: Field, value: str) -> None:
    """Separate month / day / year boxes. A bare year fills only the year: the month isn't guessed."""
    iso = value if re.fullmatch(r"\d{4}", value) else to_iso_date(value)
    if not iso:
        raise FillError(f"'{value}' isn't a date")
    parts = {"year": iso[:4], "month": iso[5:7], "day": iso[8:10]}
    missing = []
    for part in ("month", "day", "year"):
        box = frame.locator(f'[data-aa="{f.aa}"][data-aa-part="{part}"]')
        if not box.count():
            continue
        if not parts[part]:
            missing.append(part)
            continue
        box.first.focus(timeout=5_000)
        box.first.press("ControlOrMeta+a")
        box.first.press_sequentially(parts[part], delay=30)
    if missing:
        raise FillError(f"your resume only has the year; add the {' and '.join(missing)}")


def _is_place(f: Field) -> bool:
    text = f"{f.label} {f.id or ''} {f.name or ''}".lower()
    return any(w in text for w in ("location", "city", "where are you", "based"))


# :visible, since the phone field's closed list of country codes is also a listbox in the page
SUGGESTIONS = ['.dropdown-results > *:visible', '[role="listbox"] [role="option"]:visible', ".pac-item:visible",
               '[class*=suggestion]:visible']


def _type_place(frame, loc, value: str) -> bool:
    """Location fields often only accept a place picked from their suggestions (e.g. Lever), and only
    suggest on real keystrokes. Type it, then take the suggestion in that city closest to it. False: none was picked (the typed text stays)."""
    city = normalize(value.split(",")[0])
    loc.click(timeout=5_000)
    loc.fill("")
    loc.press_sequentially(value, delay=35)
    for _ in range(10):
        frame.wait_for_timeout(250)
        for sel in SUGGESTIONS:
            sugg = frame.locator(sel)
            try:
                texts = [normalize(t) for t in sugg.all_inner_texts()]
                hits = [i for i, t in enumerate(texts) if f" {city} " in f" {t} "]
                if hits:
                    best = max(hits, key=lambda i: similarity(value, texts[i]))  # the first, if equal
                    sugg.nth(best).click(timeout=2_000)
                    return True
            except Exception:
                continue
    return False


BUSY_RE = r"analy[sz]ing|parsing|uploading|processing your resume"


def wait_until_idle(page, timeout_ms: int = 20_000) -> None:
    """After an upload, some boards read the resume and rewrite fields; wait for that to finish."""
    import re as _re

    waited = 0
    page.wait_for_timeout(800)
    while waited < timeout_ms:
        try:
            busy = page.get_by_text(_re.compile(BUSY_RE, _re.I)).first
            if not (busy.count() and busy.is_visible()):
                return
        except Exception:
            return
        page.wait_for_timeout(500)
        waited += 500


HIGHLIGHT_JS = r"""
(ids) => {
  for (const id of ids) {
    for (const el of document.querySelectorAll(`[data-aa="${id}"]`)) {
      let target = el;
      if (el.getAttribute('role') === 'combobox')
        target = el.closest('[class*=control], [class*=Control]') || el.parentElement.parentElement || el;
      else if (['file', 'checkbox', 'radio'].includes(el.type) || el.tagName === 'BUTTON')
        target = el.closest('label, li, fieldset, div') || el;
      target.style.outline = '3px solid #f5a623';
      target.style.outlineOffset = '2px';
    }
  }
}
"""


def highlight(page, fields: list[Field]) -> None:
    """Outline fields the user still needs to handle."""
    by_frame: dict[int, list[str]] = {}
    for f in fields:
        by_frame.setdefault(f.frame, []).append(f.aa)
    for i, ids in by_frame.items():
        try:
            page.frames[i].evaluate(HIGHLIGHT_JS, ids)
        except Exception:
            pass
