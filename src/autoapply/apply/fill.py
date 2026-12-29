"""Put answers into form fields. Never clicks submit."""

from __future__ import annotations

import re

from .answers import match_option, to_iso_date
from .scan import Field, _open_options


class FillError(RuntimeError):
    pass


def _loc(page, f: Field, opt: int | None = None):
    frame = page.frames[f.frame]
    sel = f'[data-aa="{f.aa}"]' + (f'[data-aa-opt="{opt}"]' if opt is not None else ":not([data-aa-opt])")
    return frame, frame.locator(sel).first


def _as_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def fill(page, f: Field, value) -> None:
    """Fill one field. value: text, option text(s), file path, or 'Yes'/'No' for a checkbox."""
    frame, loc = _loc(page, f)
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
        elif f.kind == "combobox" and not f.options and _is_place(f):
            _type_place(frame, loc, str(value))  # location search boxes (e.g. Ashby): options appear as you type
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
    lb = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns")
    scope = frame.locator(f'[id="{lb}"]') if lb and frame.locator(f'[id="{lb}"]').count() else \
        loc.locator("xpath=ancestor::*[.//*[@role='option']][1]").first
    scope.locator('[role="option"]').nth(idx).click(timeout=5_000)
    frame.wait_for_timeout(150)


def _is_place(f: Field) -> bool:
    text = f"{f.label} {f.id or ''} {f.name or ''}".lower()
    return any(w in text for w in ("location", "city", "where are you", "based"))


SUGGESTIONS = ['.dropdown-results > *', '[role="listbox"] [role="option"]', ".pac-item", '[class*=suggestion]']


def _type_place(frame, loc, value: str) -> None:
    """Location fields often only accept a place picked from their suggestions (e.g. Lever),
    and only suggest on real keystrokes. Type it, then take the first suggestion if one shows up."""
    loc.click(timeout=5_000)
    loc.fill("")
    loc.press_sequentially(value, delay=35)
    for _ in range(10):
        frame.wait_for_timeout(250)
        for sel in SUGGESTIONS:
            sugg = frame.locator(sel)
            try:
                if sugg.count() and sugg.first.is_visible() and sugg.first.inner_text().strip():
                    sugg.first.click(timeout=2_000)
                    return
            except Exception:
                continue
    # no suggestion list: the typed text stays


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
