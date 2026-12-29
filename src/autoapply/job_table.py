"""Full-screen interactive job table used by `search` and `jobs` (UI only: no database, no network).

`TableState` holds what's shown and is plain Python, so it's testable without a terminal.
`browse` runs the table and returns the job id Enter was pressed on, or None when the user leaves.
Reopen it with the same state to carry on from the same place.
"""

from __future__ import annotations

import re
import textwrap
from datetime import datetime, timezone
from typing import Callable, Protocol

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

SORTS = {"match": "best match", "recent": "newest", "company": "company"}
TOGGLES = {"remote": "remote only", "new": "new only", "full": "full support only", "unapplied": "hiding applied"}

PANE_ROWS = 9
MIN_ROWS_FOR_PANE = 22
SKILLS_FROM = 120  # terminal widths at which the optional columns appear
ID_FROM = 100
LOCATION_FROM = 75

STYLE = Style.from_dict({
    "title": "bold",
    "info": "fg:ansibrightblack",
    "active": "fg:ansiyellow",
    "columns": "bold underline",
    "cursor": "reverse",
    "checked": "fg:ansimagenta bold",
    "queued": "fg:ansicyan bold",
    "saved": "fg:ansiyellow bold",
    "applied": "fg:ansicyan bold",
    "new": "fg:ansigreen bold",
    "remote": "fg:ansigreen",
    "effort": "fg:ansiyellow",
    "good": "fg:ansigreen bold",
    "fair": "fg:ansiyellow",
    "dim": "fg:ansibrightblack",
    "prompt": "fg:ansicyan bold",
    "message": "fg:ansicyan",
    "rule": "fg:ansibrightblack",
})

HELP = [
    ("↑/↓  PgUp/PgDn  Home/End", "move"),
    ("Enter", "action menu: apply, read the description, …"),
    ("Space", "check / uncheck: a, s, i then act on all checked"),
    ("a", "add to the apply queue, or take it out"),
    ("s   i   o", "save · ignore · open the posting in your browser"),
    ("u", "undo the last queue, save or ignore change"),
    ("/", "filter title, company, location (Esc clears it)"),
    ("t", "sort: best match → newest → company"),
    ("r   n", "only remote · only new"),
    ("f   h", "only full-support sites · hide applied"),
    ("d   ?", "details pane · this help"),
    ("q  Esc", "leave the table"),
]


class Actions(Protocol):
    """What the keys do. Each returns a message for the footer and updates the rows it changed."""

    def toggle_queue(self, rows: list[dict]) -> str: ...
    def save(self, rows: list[dict]) -> str: ...
    def ignore(self, rows: list[dict]) -> str: ...
    def undo(self) -> str: ...
    def open(self, row: dict) -> str: ...


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w+#]+", " ", s.lower()).split())


def _posted(row: dict) -> datetime:
    dt = row.get("posted")
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class TableState:
    def __init__(self, rows: list[dict], title: str, show_ignored: bool = False):
        self.rows = rows  # best first; that order is the "best match" sort
        self.title = title
        self.show_ignored = show_ignored
        self.query = ""
        self.sort = "match"
        self.toggles: set[str] = set()
        self.checked: set[int] = set()
        self.idx = 0
        self.top = 0
        self.page = 10  # rows that fit on screen, set while drawing
        self.cursor_id: int | None = rows[0]["id"] if rows else None
        self.show_pane = True
        self.show_help = False
        self.message = ""
        self._text = {r["id"]: _norm(f"{r['title']} {r['company']} {r['location'] or ''}") for r in rows}

    def _shown(self, r: dict) -> bool:
        if r["status"] == "ignored" and not self.show_ignored:
            return False
        t = self.toggles
        if ("remote" in t and not r["remote"]) or ("new" in t and not r["new"]) \
                or ("full" in t and not r.get("full")) or ("unapplied" in t and r["applied"]):
            return False
        text = self._text[r["id"]]
        return all(word in text for word in _norm(self.query).split())

    def visible(self) -> list[dict]:
        rows = [r for r in self.rows if self._shown(r)]
        if self.sort == "recent":
            rows.sort(key=_posted, reverse=True)
        elif self.sort == "company":
            rows.sort(key=lambda r: r["company"].lower())
        return rows

    def sync(self) -> list[dict]:
        """Visible rows, with the cursor kept on its job (or the nearest row if that job is gone)."""
        rows = self.visible()
        for i, r in enumerate(rows):
            if r["id"] == self.cursor_id:
                self.idx = i
                break
        else:
            self.idx = max(0, min(self.idx, len(rows) - 1))
            self.cursor_id = rows[self.idx]["id"] if rows else None
        if self.idx < self.top:
            self.top = self.idx
        elif self.idx >= self.top + self.page:
            self.top = self.idx - self.page + 1
        self.top = max(0, min(self.top, len(rows) - self.page))
        return rows

    def current(self) -> dict | None:
        rows = self.sync()
        return rows[self.idx] if rows else None

    def move(self, n: int) -> None:
        rows = self.sync()
        if rows:
            self.idx = max(0, min(self.idx + n, len(rows) - 1))
            self.cursor_id = rows[self.idx]["id"]

    def set_query(self, text: str) -> None:
        self.query = text
        if not any(r["id"] == self.cursor_id for r in self.visible()):
            self.idx, self.cursor_id = 0, None  # start from the first hit

    def cycle_sort(self) -> None:
        keys = list(SORTS)
        self.sort = keys[(keys.index(self.sort) + 1) % len(keys)]

    def toggle(self, name: str) -> None:
        self.toggles ^= {name}

    def toggle_check(self) -> None:
        row = self.current()
        if row:
            self.checked ^= {row["id"]}
            self.move(1)

    def targets(self) -> list[dict]:
        """What a / s / i act on: the checked jobs (even ones a filter hides), else the highlighted one."""
        if self.checked:
            return [r for r in self.rows if r["id"] in self.checked]
        row = self.current()
        return [row] if row else []


# ---------------------------------------------------------------------------
# drawing
# ---------------------------------------------------------------------------

Fragments = list[tuple[str, str]]


def _clean(s: str | None) -> str:
    return " ".join((s or "").split())


def _width(frags: Fragments) -> int:
    return sum(get_cwidth(t) for _, t in frags)


def fit(frags: Fragments, width: int, right: bool = False) -> Fragments:
    """Cut or pad to exactly `width` terminal cells."""
    total = _width(frags)
    if total <= width:
        pad = [("", " " * (width - total))]
        return pad + frags if right else frags + pad
    out: Fragments = []
    left = width - 1  # room for the ellipsis
    for style, text in frags:
        kept = ""
        for ch in text:
            w = get_cwidth(ch)
            if w > left:
                out += [(style, kept + "…"), ("", " " * left)]
                return out
            kept += ch
            left -= w
        out.append((style, kept))
    return out


def columns(width: int) -> list[tuple[str, int]]:
    """(name, width) of the columns that fit a terminal this wide."""
    fixed = [("match", 5), ("company", 16 if width >= 60 else 8)]
    if width >= ID_FROM:
        fixed.insert(0, ("id", 6))
    flex = [("title", 3)]
    if width >= LOCATION_FROM:
        flex.append(("location", 2))
    if width >= SKILLS_FROM:
        flex.append(("skills", 2))
    names = len(fixed) + len(flex) + 1
    room = max(10, width - 6 - sum(w for _, w in fixed) - 6 - (names - 1))  # 6: markers, 6: posted
    parts = sum(p for _, p in flex)
    sized = [(n, room * p // parts) for n, p in flex]
    sized[0] = ("title", sized[0][1] + room - sum(w for _, w in sized))
    out = fixed + sized
    at = next((i for i, (n, _) in enumerate(out) if n == "skills"), len(out))
    out.insert(at, ("posted", 6))
    return out


LABELS = {"id": "ID", "match": "Match", "company": "Company", "title": "Title", "location": "Location",
          "posted": "Posted", "skills": "Your skills it mentions"}
RIGHT = {"id", "match", "posted"}


def _title_cell(r: dict, width: int) -> Fragments:
    head: Fragments = []
    if r["applied"]:
        head.append(("class:applied", "✓ applied "))
    elif r["status"] == "saved":
        head.append(("class:saved", "★ "))
    elif r["status"] in ("ignored", "closed"):
        head.append(("class:dim", f"{r['status']} "))
    head.append(("", _clean(r["title"])))
    tail: Fragments = []
    if r["also"]:
        tail.append(("class:dim", f" +{len(r['also'])} loc"))
    if r["new"] and not r["applied"]:
        tail.append(("class:new", " new"))
    if r.get("site") and not r.get("full"):
        tail.append(("class:effort", f" · {r['site']}"))
    while tail and _width(tail) > width - 15:  # narrow: the site goes first (the details pane has it)
        tail.pop()
    tail_width = _width(tail)
    # Only pad after the tail, so the markers sit next to the title.
    return fit(fit(head, min(_width(head), width - tail_width)) + tail, width)


def row_fragments(r: dict, cols: list[tuple[str, int]], checked: bool, cursor: bool) -> Fragments:
    out: Fragments = [("", "» " if cursor else "  "),
                      ("class:checked", "x " if checked else "  "),
                      ("class:queued", "Q " if r.get("queued") else "  ")]
    for i, (name, width) in enumerate(cols):
        if name == "title":
            cell = _title_cell(r, width)
        else:
            if name == "match":
                m = r["match"]
                cell = [("class:dim", "-")] if m is None else [
                    ("class:good" if m >= 60 else "class:fair" if m >= 35 else "class:dim", f"{m}%")]
            elif name == "location":
                cell = ([("class:remote", "● ")] if r["remote"] else []) + [("", _clean(r["location"]) or "-")]
            elif name == "posted":
                cell = [("", r.get("ago") or "-")]
            elif name == "skills":
                cell = [("class:dim", _clean(r["skills"]))]
            else:
                cell = [("", _clean(str(r[name])))]
            cell = fit(cell, width, right=name in RIGHT)
        out += ([("", " ")] if i else []) + cell
    if cursor:
        out = [(f"{style} class:cursor", text) for style, text in out]
    elif r["applied"]:
        out = [(f"{style} class:dim", text) for style, text in out]
    return out


def browse(state: TableState, actions: Actions, details: Callable[[dict], tuple[str, str]]) -> int | None:
    """Run the table. `details(row)` gives (one line of facts, description) for the pane."""
    query = Buffer(multiline=False)
    query.text = state.query
    query.cursor_position = len(state.query)
    query.on_text_changed += lambda _: state.set_query(query.text)
    cache: dict[int, tuple[str, str]] = {}

    def size():
        return get_app().output.get_size()

    def pane_on() -> bool:
        return state.show_pane and not state.show_help and size().rows >= MIN_ROWS_FOR_PANE

    filter_on = Condition(lambda: bool(state.query) or get_app().layout.has_focus(query))

    def header():
        shown, total = len(state.visible()), sum(r["status"] != "ignored" or state.show_ignored for r in state.rows)
        count = f"{total}" if shown == total else f"{shown} of {total}"
        frags = [("class:title", _clean(state.title)), ("class:info", f"  {count} jobs · sorted by {SORTS[state.sort]}")]
        for name, label in TOGGLES.items():
            if name in state.toggles:
                frags.append(("class:active", f" · {label}"))
        if state.checked:
            hidden = len(state.checked - {r["id"] for r in state.visible()})
            frags.append(("class:checked", f" · {len(state.checked)} checked" + (f" ({hidden} hidden)" if hidden else "")))
        # Cut the title, not the counts, when it's too long.
        rest = _width(frags[1:])
        width = size().columns
        return fit(fit(frags[:1], min(_width(frags[:1]), max(8, width - rest))) + frags[1:], width)

    def body():
        width, height = size()[1], size()[0]
        if state.show_help:
            return [f for keys, what in HELP for f in (("class:prompt", f"  {keys:<26}"), ("", f"{what}\n"))]
        used = 3 + filter_on() + (PANE_ROWS if pane_on() else 0)  # header, columns, footer
        state.page = max(1, height - used - 1)
        cols = columns(width)
        out: Fragments = [("", "      ")]
        for i, (name, w) in enumerate(cols):
            out += ([("", " ")] if i else []) + [("class:columns", t) for _, t in
                                                 fit([("", LABELS[name])], w, right=name in RIGHT)]
        out.append(("", "\n"))
        rows = state.sync()
        if not rows:
            out.append(("class:active", "\n  No jobs match. " + (
                "Press Esc to clear the filter." if state.query else "Turn off a toggle (r n f h)." if state.toggles
                else "Press q to leave.")))
        for i, r in enumerate(rows[state.top:state.top + state.page], state.top):
            out += row_fragments(r, cols, r["id"] in state.checked, i == state.idx) + [("", "\n")]
        return out[:-1] if rows else out

    def pane():
        width = size().columns
        out: Fragments = [("class:rule", "─" * width + "\n")]
        row = state.current()
        if row is None:
            return out
        if row["id"] not in cache:
            cache[row["id"]] = details(row)
        facts, description = cache[row["id"]]
        text = _clean(description) or "No description saved yet. Press Enter, then “Read description”, to fetch it."
        lines = [("class:title", f"{_clean(row['title'])} @ {_clean(row['company'])}  #{row['id']}"),
                 ("class:info", _clean(facts)),
                 ("class:info", f"Location: {_clean(row['location']) or '-'}"),
                 ("class:info", f"Your skills: {_clean(row['skills']) or '-'}")]
        lines += [("", t) for t in textwrap.wrap(text[:3000], max(20, width - 2))]
        for style, t in lines[:PANE_ROWS - 1]:
            out += fit([(style, f" {t}")], width) + [("", "\n")]
        return out[:-1]

    def footer():
        width = size().columns
        keys = "↑/↓ move · Enter actions · Space check · a queue · s save · i ignore · o open · u undo · / filter · t sort · ? all keys · q quit"
        if get_cwidth(keys) > width:
            keys = "Enter actions · a queue · s save · i ignore · / filter · ? keys · q quit"
        return fit([("class:message", state.message)], width) + [("", "\n")] + fit([("class:info", keys)], width)

    typing = has_focus(query)
    kb = KeyBindings()

    def on(*keys, everywhere: bool = False):
        def deco(fn):
            for k in keys:
                kb.add(k, filter=Condition(lambda: True) if everywhere else ~typing, eager=True)(fn)
            return fn
        return deco

    def run(fn: Callable[[], str]) -> None:
        try:
            state.message = fn()
        except Exception as e:  # e.g. the database is locked: keep the table alive
            state.message = f"That didn't work: {type(e).__name__}: {_clean(str(e))}"

    def bulk(fn: Callable[[list[dict]], str]) -> None:
        rows = state.targets()
        if rows:
            run(lambda: fn(rows))
            state.checked.clear()

    on("up", everywhere=True)(lambda e: state.move(-1))
    on("down", everywhere=True)(lambda e: state.move(1))
    on("pageup", everywhere=True)(lambda e: state.move(-state.page))
    on("pagedown", everywhere=True)(lambda e: state.move(state.page))
    on("home")(lambda e: state.move(-len(state.rows)))
    on("end")(lambda e: state.move(len(state.rows)))
    on("space")(lambda e: state.toggle_check())
    on("a")(lambda e: bulk(actions.toggle_queue))
    on("s")(lambda e: bulk(actions.save))
    on("i")(lambda e: bulk(actions.ignore))
    on("u")(lambda e: run(actions.undo))
    on("t")(lambda e: state.cycle_sort())
    on("r")(lambda e: state.toggle("remote"))
    on("n")(lambda e: state.toggle("new"))
    on("f")(lambda e: state.toggle("full"))
    on("h")(lambda e: state.toggle("unapplied"))

    @on("o")
    def _(event):
        row = state.current()
        if row:
            run(lambda: actions.open(row))

    @on("d")
    def _(event):
        state.show_pane = not state.show_pane

    @on("?")
    def _(event):
        state.show_help = not state.show_help

    @on("/")
    def _(event):
        state.show_help = False
        event.app.layout.focus(query)

    @on("enter", everywhere=True)
    def _(event):
        if event.app.layout.has_focus(query):
            event.app.layout.focus(table)
        elif state.show_help:
            state.show_help = False
        elif (row := state.current()):
            event.app.exit(result=row["id"])

    @on("escape", everywhere=True)
    def _(event):
        if event.app.layout.has_focus(query) or state.query:
            query.text = ""
            event.app.layout.focus(table)
        elif state.show_help:
            state.show_help = False
        else:
            event.app.exit(result=None)

    on("q")(lambda e: e.app.exit(result=None))
    on("c-c", everywhere=True)(lambda e: e.app.exit(result=None))

    table = Window(FormattedTextControl(body, focusable=True, show_cursor=False), wrap_lines=False)
    layout = Layout(HSplit([
        Window(FormattedTextControl(header), height=1),
        ConditionalContainer(VSplit([
            Window(FormattedTextControl([("class:prompt", " / ")]), width=3, height=1),
            Window(BufferControl(query), height=1),
        ]), filter=filter_on),
        table,
        ConditionalContainer(Window(FormattedTextControl(pane), height=PANE_ROWS), filter=Condition(pane_on)),
        Window(FormattedTextControl(footer), height=2),
    ]), focused_element=table)
    app: Application = Application(layout=layout, key_bindings=kb, style=STYLE, full_screen=True)
    app.ttimeoutlen = 0.05  # Esc reacts at once

    def clear_message(_):
        state.message = ""
    app.key_processor.before_key_press += clear_message
    return app.run()
