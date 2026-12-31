"""Apply to one job: open the form, fill what we know, ask only what's new, you review and submit.

Order of answers for each question:
  1. saved answer (answers.yaml): exact question, same meaning (standard), or a very similar question
  2. your resume (name, email, phone, links, school…)
  3. AI draft for required open-ended questions
  4. ask you in the terminal, then remember it
Cover letters are your choice each time: one written for the job, a file of yours, or none.
Optional questions we have no answer for are left blank. Nothing is ever submitted for you.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import questionary
import typer
from rich.console import Console
from rich.markup import escape as esc
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .. import config, db, picker
from ..llm import LLMError
from ..models import Application, Job, MasterResume
from . import cover, essay, fill, scan, sites
from .answers import ASK_IF_OPTIONAL, SENSITIVE, AnswerStore, ResumeFacts, describe, match_option, normalize, standard_key, to_iso_date

console = Console()
SKIP = "↷ Skip — I'll answer it in the browser"
_pool = ThreadPoolExecutor(max_workers=1)


def ask(q):
    """questionary can't run inside Playwright's event loop, so prompts run on a worker thread."""
    return _pool.submit(q.ask).result()


def form_url(job: Job) -> str:
    return sites.for_job(job).form_url(job)


@dataclass
class Planned:
    field: scan.Field
    value: object = None
    source: str = "skip"  # saved | similar | resume | file | ai | you | page | skip | ask | essay | failed
    key: str | None = None
    note: str = ""
    filled: object = None  # what we actually put in
    wanted: str = ""  # our answer, when the site has no exact match for it
    choices: list[str] = field(default_factory=list)  # nothing matched exactly: what the site offers instead

    @property
    def needs_user(self) -> bool:
        return self.field.required and self.value is None


@dataclass
class Result:
    plans: list[Planned] = field(default_factory=list)
    submitted: bool = False
    url: str = ""
    cover_letter: Path | None = None


TRANSCRIPT_RE = re.compile(r"transcript|academic record|grade report|record of grades", re.I)


def keep_transcript(src: Path) -> Path:
    """Copy a transcript into the AutoApply home and remember it for future applications."""
    dest = config.keep_document(src, "transcript")
    cfg = config.load_config()
    cfg.transcript_file = str(dest)
    config.save_config(cfg)
    return dest


def saved_transcript(cfg: config.Config | None = None) -> Path | None:
    cfg = cfg or config.load_config()
    if cfg.transcript_file and Path(cfg.transcript_file).is_file():
        return Path(cfg.transcript_file)
    return None


class Applier:
    def __init__(self, job: Job, resume: MasterResume | None, resume_file: Path, *, interactive: bool = True,
                 use_ai: bool = True, store: AnswerStore | None = None, llm=None,
                 transcript_file: Path | None = None, ask_optional: bool = True,
                 history: MasterResume | None = None):
        self.job = job
        self.ask_optional = ask_optional  # also ask about optional questions with no known answer
        self.resume = resume
        self.history = history or resume  # jobs and schools, for forms that ask for each one separately
        self.resume_file = resume_file
        self.transcript_file = transcript_file
        self.interactive = interactive
        self.use_ai = use_ai
        self.store = store or AnswerStore.load()
        self.facts = ResumeFacts.from_resume(resume)
        self.llm = llm
        self.drafts: dict[str, str] = {}  # question -> AI draft, so a re-scan doesn't draft it again
        self.cover_text: str | None = None  # the letter chosen for this application
        self.cover_file: Path | None = None
        self.cover_skipped = False  # you said no cover letter; don't ask again on the next page
        self.filled_before: dict[str, object] = {}  # question -> what we filled on an earlier scan

    # -- planning ------------------------------------------------------------

    def _fit(self, f: scan.Field, value):
        """Convert a saved/known answer into something this field accepts, or None."""
        if value is None or value == "":
            return None
        if f.kind in ("date", "monthyear", "dateparts"):
            return to_iso_date(value)
        if f.kind == "prompt":  # options only show up as you search
            return [str(v) for v in value] if isinstance(value, list) else str(value)
        if f.kind in ("select", "combobox", "listbox", "radio", "yesno"):
            if not f.options:
                return str(value) if f.kind in ("combobox", "listbox") else None
            vals = value if isinstance(value, list) else [value]
            idx = [match_option(str(v), f.options) for v in vals]
            if any(i is None for i in idx):
                return None
            picked = [f.options[i] for i in idx]
            return picked if f.multiple else picked[0]
        if f.kind == "checkboxes":
            vals = value if isinstance(value, list) else [value]
            idx = [match_option(str(v), f.options) for v in vals]
            if any(i is None for i in idx):
                return None
            return [f.options[i] for i in idx]
        if f.kind == "checkbox":
            v = str(value).strip().lower()
            return "Yes" if v in ("yes", "true", "1", "y", "checked") else "No"
        if isinstance(value, list):
            return ", ".join(map(str, value))
        return str(value)

    def plan_field(self, f: scan.Field) -> Planned:
        where = f"{f.label} {f.id or ''} {f.name or ''}".lower()
        if self._is_cover(f):
            return self._plan_cover(f)
        if f.kind == "file":
            if TRANSCRIPT_RE.search(where):
                if self.transcript_file:
                    return Planned(f, str(self.transcript_file), "file", key="transcript")
                return Planned(f, None, self._unknown(f), key="transcript",
                               note="no transcript saved yet (`resume transcript <file>`)")
            if re.search(r"resume|\bcv\b", where):
                return Planned(f, str(self.resume_file), "file")
            return Planned(f, None, self._unknown(f), note="file upload")
        note = ""
        hit = self.store.lookup(f.label)
        if hit:
            value, src, key = hit
            fitted = self._fit(f, value)
            if fitted is not None:
                return Planned(f, fitted, src, key=key)
            note = f"saved answer “{value}” isn't an option here"
        key = standard_key(f.label)
        if key and key not in SENSITIVE and key in self.facts.values:
            fitted = self._fit(f, self.facts.values[key])
            if fitted is not None:
                return Planned(f, fitted, "resume", key=key)
        if f.is_essay and not key:
            # AI drafts only required essays; optional ones are yours to answer or skip.
            return Planned(f, None, "essay" if f.required else self._unknown(f), note=note)
        return Planned(f, None, self._unknown(f, key), key=key, note=note)

    @staticmethod
    def _is_cover(f: scan.Field) -> bool:
        if f.kind == "file":  # "Resume and cover letter" in one upload gets the resume
            return bool(cover.COVER_RE.search(f"{f.label} {f.id or ''} {f.name or ''}")) \
                and not re.search(r"resume|\bcv\b", f.label, re.I)
        return f.kind == "textarea" and bool(cover.COVER_RE.search(f.label)) and len(f.label.split()) <= 9

    def _plan_cover(self, f: scan.Field) -> Planned:
        value = self.cover_text if f.kind == "textarea" else self.cover_file and str(self.cover_file)
        if value:
            return Planned(f, value, "ai" if f.kind == "textarea" else "file", key="cover_letter")
        source = "skip" if self.cover_skipped and not f.required else self._unknown(f)
        return Planned(f, None, source, key="cover_letter")

    def _unknown(self, f: scan.Field, key: str | None = None) -> str:
        """What to do with a question we have no answer for: ask you, or leave it blank."""
        return "ask" if f.required or self.ask_optional or key in ASK_IF_OPTIONAL else "skip"

    def plan(self, fields: list[scan.Field], current: dict | None = None, known: dict | None = None) -> list[Planned]:
        """Plan every field. Fields that already have a value on the page (filled on an earlier
        scan, or by you in the browser) are left alone. `known`: answers from the site's adapter."""
        plans = []
        for f in fields:
            now = (current or {}).get(f.aa)
            if isinstance(now, list):
                now = [x for x in now if x] or None
            if now and f.kind != "file":
                p = Planned(f, now, "page")
                p.filled = self.filled_before.get(f.label)  # so edits you made in the browser can still be saved
                plans.append(p)
            elif f.aa in (known or {}):
                value = known[f.aa]
                fitted = str(value) if value is not None and f.kind == "dateparts" else self._fit(f, value)
                note = f"“{value}” isn't an option here" if value is not None and fitted is None else ""
                p = Planned(f, fitted, "resume" if fitted is not None else "browser" if f.required else "skip", note=note)
                if note and f.options:
                    self._use_choice(p, str(value), f.options)
                plans.append(p)
            else:
                plans.append(self.plan_field(f))
        return plans

    # -- asking --------------------------------------------------------------

    def _prompt(self, p: Planned):
        f = p.field
        key = standard_key(f.label)
        hint = f"  [dim](saved as “{describe(key)}” — reused for any wording of this question)[/dim]" if key else ""
        console.print(f"\n[bold]{esc(f.label)}[/bold]{' [red]*[/red]' if f.required else ''}{hint}")
        if p.note:
            console.print(f"[yellow]{esc(p.note)}[/yellow]")
        if f.kind in ("select", "combobox", "listbox", "radio", "yesno") and f.options:
            if f.multiple:
                return ask(picker.checkbox("Pick all that apply:", f.options)) or None
            ans = ask(picker.select("Answer:", f.options, pinned=[SKIP]))
            return None if ans in (None, SKIP) else ans
        if f.kind == "checkboxes":
            return ask(picker.checkbox("Pick all that apply:", f.options)) or None
        if f.kind == "checkbox":
            ans = ask(questionary.select("Check this box?", choices=["Yes", "No", SKIP]))
            return None if ans in (None, SKIP) else ans
        if f.kind == "file":
            ans = ask(questionary.path("File to upload (blank to skip):"))
            return ans.strip() if ans and ans.strip() else None
        if f.kind == "prompt":
            console.print("[dim]The site has its own list for this. Type your answer; if it isn't an exact match, you'll pick from the list.[/dim]")
        default = self.facts.values.get(key or "", "")
        ans = ask(questionary.text("Answer (blank to skip):", default=default, multiline=f.kind == "textarea"))
        return ans.strip() if ans and ans.strip() else None

    def ask_cover_letter(self, plans: list[Planned]) -> None:
        """The form wants a cover letter: write one for this job, take a file of yours, or leave it out."""
        todo = [p for p in plans if p.key == "cover_letter" and p.source == "ask"]
        if not todo or not self.interactive:
            return
        self._choose_cover(any(p.field.required for p in todo), any(p.field.kind == "file" for p in todo))
        for p in todo:
            new = self._plan_cover(p.field)
            if new.value or not p.field.required:
                p.value, p.source = new.value, new.source if new.value else "skip"

    def _choose_cover(self, required: bool, upload: bool) -> None:
        can_write = self.use_ai and self.resume is not None
        text = cover.saved(self.job, self.resume) if self.resume else None
        pdf = cover.paths(self.job, self.resume)[0] if text else None
        console.print(f"\n[bold]{esc(self.job.company)} asks for a cover letter[/bold]"
                      f"{' [red]*[/red]' if required else ' [dim](optional)[/dim]'}")
        if text:
            self._show_cover(text)
        while True:
            Choice = questionary.Choice
            choices = []
            if text:
                choices += [Choice("Use this cover letter", value="use"), Choice("Preview the PDF", value="preview"),
                            Choice("Edit the text", value="edit")]
            if can_write:
                choices.append(Choice("Write it again" if text else "Write one tailored to this job", value="write"))
            if upload:
                choices.append(Choice("Upload a file of mine", value="file"))
            choices.append(Choice("No cover letter" if not required else SKIP, value="skip"))
            pick = ask(questionary.select("Cover letter:", choices=choices))
            if pick == "use":
                self.cover_text, self.cover_file = text, pdf
                return
            if pick == "preview":
                console.print(f"[dim]Opening {esc(str(pdf))}[/dim]")
                typer.launch(str(pdf))
            elif pick in ("edit", "write"):
                try:
                    if pick == "edit":
                        new = (_pool.submit(typer.edit, text).result() or "").strip()  # None: closed unchanged
                    else:
                        with console.status("Writing a cover letter for this job…"):
                            new = cover.draft(self.job, self.resume, self.llm)
                    if new:
                        with console.status("Laying it out…"):  # on the worker thread: it runs its own browser
                            pdf = _pool.submit(cover.save, new, self.job, self.resume).result()
                        text = new
                        self._show_cover(text)
                except Exception as e:  # an AI, editor or PDF problem mustn't end the application
                    why = (str(e).splitlines() or [type(e).__name__])[0]
                    console.print(f"[yellow]Couldn't {pick} the cover letter: {esc(why)}[/yellow]")
            elif pick == "file":
                ans = (ask(questionary.path("Cover letter file (blank to go back):")) or "").strip()
                path = Path(ans).expanduser()
                if ans and path.is_file():
                    self.cover_file = path
                    return
                if ans:
                    console.print(f"[yellow]No file at {esc(ans)}.[/yellow]")
            else:
                self.cover_skipped = True
                return

    def _show_cover(self, text: str) -> None:
        console.print(Panel(Text(text), title="Cover letter", title_align="left"))
        invented, posting_only = cover.check(cover.body(text), self.resume, self.job)
        if invented or posting_only:
            console.print(f"[yellow]Not on your resume, so check what the letter says about them: "
                          f"{esc(', '.join([*invented, *posting_only]))}[/yellow]")

    def ask_unknowns(self, plans: list[Planned]) -> None:
        self.ask_cover_letter(plans)
        todo = [p for p in plans if p.source == "ask" and p.key != "cover_letter"]
        if not todo or not self.interactive:
            return
        console.print(f"\n[bold cyan]{len(todo)} question{'s' if len(todo) != 1 else ''} I haven't seen before.[/bold cyan] "
                      "Answer once and they're saved for every future application.")
        for p in todo:
            value = self._prompt(p)
            if value is None:
                if not p.field.required:
                    p.source = "skip"  # you chose to leave it blank
                continue
            p.value, p.source = value, "you"
            if p.field.kind in ("date", "monthyear", "dateparts"):
                p.value = to_iso_date(value) or value
            if p.field.kind == "file":
                if p.key == "transcript" and Path(value).expanduser().is_file():
                    self.transcript_file = keep_transcript(Path(value))
                    p.value = str(self.transcript_file)
                    console.print(f"[dim]Saved as your transcript; it'll be uploaded automatically from now on.[/dim]")
            else:
                p.key = self.store.remember(p.field.label, value)
        self.store.save()

    def draft_essays(self, plans: list[Planned]) -> None:
        todo = [p for p in plans if p.source == "essay"]
        if not todo:
            return
        if not (self.use_ai and self.resume):
            for p in todo:
                p.source = "ask"
            return
        for p in todo:
            if p.field.label in self.drafts:
                p.value, p.source = self.drafts[p.field.label], "ai"
                continue
            try:
                with console.status(f"Drafting an answer: {p.field.label[:60]}…"):
                    p.value = essay.draft(p.field.label, self.job, self.resume, self.llm)
                p.source = "ai"
                self.drafts[p.field.label] = p.value
            except LLMError as e:
                p.source, p.note = "ask", f"AI draft failed: {e}"

    # -- filling ---------------------------------------------------------------

    def fill_all(self, page, plans: list[Planned]) -> None:
        # Uploads first: some forms parse the resume and overwrite fields after an upload,
        # so wait for that before filling everything else.
        files = [p for p in plans if p.field.kind == "file"]
        rest = [p for p in plans if p.field.kind != "file"]
        for group in (files, rest):
            for p in group:
                if p.value is None:
                    continue
                if p.source == "page":
                    continue
                try:
                    self._fill_one(page, p)
                except fill.NoMatch as e:
                    self._use_choice(p, str(p.value), e.options)
                    if p.source == "saved":
                        try:
                            self._fill_one(page, p)
                            continue
                        except fill.FillError:
                            pass
                    p.note, p.source = str(e), "failed"
                    p.choices = e.options
                except fill.FillError as e:
                    p.note = f"couldn't fill: {e}"
                    p.source = "failed"
            if group is files and any(p.filled for p in files):
                fill.wait_until_idle(page)
        self._refill_cleared(page, plans)
        fill.highlight(page, [p.field for p in plans if p.needs_user or p.source == "failed"])

    def _fill_one(self, page, p: Planned) -> None:
        missed = fill.fill(page, p.field, p.value)
        if missed:
            p.note = f"not in the site's list: {', '.join(missed)}"
        p.filled = p.value
        self.filled_before[p.field.label] = p.value

    @staticmethod
    def _choice_question(p: Planned, value: str) -> str:
        return f"{p.field.label.split(': ', 1)[-1]}: closest to “{value}”"

    def _use_choice(self, p: Planned, value: str, options: list[str]) -> None:
        """The site doesn't offer `value`. Use what you picked instead last time, or have you pick."""
        saved = self.store.learned.get(normalize(self._choice_question(p, value)))
        if saved and saved["answer"] in options:
            p.value, p.source = saved["answer"], "saved"
        else:
            p.choices, p.wanted = options, value

    def pick_choices(self, page, plans: list[Planned]) -> None:
        """Offer the site's own options, in the terminal, where our answer had no exact match."""
        if not self.interactive:
            return
        for p in plans:
            wanted = p.wanted or str(p.value)
            for _ in range(4):  # a category can open another list
                if not p.choices:
                    break
                console.print(f"\n[bold]{esc(p.field.label)}[/bold]\n[yellow]{esc(p.note)}. These are the site's options:[/yellow]")
                ans = ask(picker.select("Pick one:", list(p.choices), pinned=[SKIP]))
                p.choices = []
                if ans in (None, SKIP):
                    break
                p.value = ans
                try:
                    self._fill_one(page, p)
                except fill.NoMatch as e:
                    p.note, p.source, p.choices = str(e), "failed", e.options
                except fill.FillError as e:
                    p.note, p.source = f"couldn't fill: {e}", "failed"
                else:
                    p.note, p.source = "", "you"
                    q = self._choice_question(p, wanted)
                    self.store.learned[normalize(q)] = {"question": q, "answer": ans}
                    self.store.save()
        fill.highlight(page, [p.field for p in plans if p.needs_user or p.source == "failed"])

    def _refill_cleared(self, page, plans: list[Planned]) -> None:
        """Some boards finish reading the uploaded resume late and blank out fields we already filled
        (seen on Ashby with School). Read the form back and fill anything that came back empty."""
        page.wait_for_timeout(1000)
        for attempt in range(2):
            try:
                now = scan.read_values(page)
            except Exception:
                return
            def empty(v) -> bool:
                return not ([x for x in v if x] if isinstance(v, list) else v)

            cleared = [p for p in plans if p.filled is not None and p.source != "page"
                       and p.field.kind != "file" and empty(now.get(p.field.aa))]
            if not cleared:
                return
            for p in cleared:
                try:
                    fill.fill(page, p.field, p.value)
                except fill.FillError as e:
                    p.note, p.source = f"couldn't fill: {e}", "failed"
            page.wait_for_timeout(800)

    # -- reporting / learning --------------------------------------------------

    SOURCE_STYLE = {
        "saved": ("saved", "green"), "similar": ("similar question — check", "yellow"),
        "resume": ("resume", "green"), "file": ("resume file", "green"), "ai": ("AI draft — review", "cyan"),
        "you": ("you (saved)", "green"), "page": ("already on the form", "dim"), "skip": ("left blank", "dim"), "ask": ("YOU, in the browser", "bold yellow"),
        "essay": ("YOU, in the browser", "bold yellow"), "failed": ("YOU, in the browser", "bold red"),
        "browser": ("YOU, in the browser", "bold yellow"),
    }

    def summary(self, plans: list[Planned]) -> Table:
        t = Table(title=f"{self.job.title} @ {self.job.company}", expand=True, show_lines=False)
        t.add_column("Question", ratio=3)
        t.add_column("Answer", ratio=3)
        t.add_column("From", no_wrap=True)
        for p in plans:
            if p.source == "skip" and not p.field.required:
                continue
            label, style = self.SOURCE_STYLE.get(p.source, (p.source, ""))
            if p.source == "file" and p.key == "transcript":
                label = "saved transcript"
            if p.source == "file" and p.key == "cover_letter":
                label = "cover letter"
            if p.source in ("ask", "essay") and not p.field.required and not self.ask_optional \
                    and p.key not in ASK_IF_OPTIONAL:
                continue
            val = p.value
            if p.field.kind == "file" and val:
                val = Path(str(val)).name
            if isinstance(val, list):
                val = ", ".join(val)
            text = "" if val is None else str(val)
            text = text if len(text) <= 120 else text[:117] + "…"
            q = Text(p.field.label[:110] + ("…" if len(p.field.label) > 110 else ""))
            if p.field.required:
                q.append(" *", style="red")
            src = Text(label, style=style)
            if p.note and p.source == "failed":
                src.append(f"\n{p.note[:60]}", style="dim")
            elif p.note and p.filled is not None and p.field.multiple:
                text += f"\n({p.note})"
            t.add_row(q, Text(text), src)
        return t

    def learn_from_browser(self, plans: list[Planned], final: dict) -> None:
        """Offer to save answers the user typed or changed in the browser."""
        self.learn_from_steps([(plans, final)])

    def learn_from_steps(self, steps: list[tuple[list[Planned], dict]]) -> None:
        """Same, for a form that spanned several pages: each page's plans with what it last showed."""
        changes: list[tuple[Planned, object]] = []
        seen: set[str] = set()
        for plans, final in steps:
            for p, v in self._changes(plans, final):
                if p.field.label not in seen:
                    seen.add(p.field.label)
                    changes.append((p, v))
        if not changes or not self.interactive:
            return
        choices = [questionary.Choice(f"{p.field.label[:70]} → {', '.join(v) if isinstance(v, list) else v}"[:110],
                                      value=i, checked=True) for i, (p, v) in enumerate(changes)]
        picked = ask(questionary.checkbox(
            f"You answered or changed {len(changes)} question(s) in the browser. Save them for next time?",
            choices=choices))
        for i in picked or []:
            p, v = changes[i]
            self.store.remember(p.field.label, v)
        if picked:
            self.store.save()
            console.print(f"[green]Saved {len(picked)} answer(s).[/green]")

    def _changes(self, plans: list[Planned], final: dict) -> list[tuple[Planned, object]]:
        changes: list[tuple[Planned, object]] = []
        for p in plans:
            f = p.field
            if f.kind in ("file", "textarea") or p.source in ("ai", "browser") or f.entry:
                continue
            now = final.get(f.aa)
            if isinstance(now, list):
                now = [x for x in now if x]
                if not now:
                    continue
                now_val = now if f.kind == "checkboxes" or f.multiple else now[0]
            else:
                if not now:
                    continue
                now_val = now
            before = p.filled
            if f.kind in ("date", "monthyear", "dateparts") and to_iso_date(now_val) == before:
                continue  # same date, just shown in the site's format
            b = normalize(", ".join(before)) if isinstance(before, list) else normalize(str(before or ""))
            n = normalize(", ".join(now_val)) if isinstance(now_val, list) else normalize(str(now_val))
            # a site expanding what we typed ("Austin, TX" -> "Austin, TX, USA") isn't the user's edit
            if b and (n == b or n.startswith(b)):
                continue
            if b != n:
                changes.append((p, now_val))
        return changes


# ---------------------------------------------------------------------------
# browser session
# ---------------------------------------------------------------------------

CAPTURE_JS = r"""
() => {
  if (window.__aaHooked) return;
  window.__aaHooked = true;
  const send = () => { try { window.__aaSnapshot(window.__aaRead()); } catch (e) {} };
  document.addEventListener('submit', send, true);
  document.addEventListener('click', (e) => {
    const b = e.target.closest('button, input[type=submit]');
    if (b && /submit|apply|send|next|continue|review|save/i.test(b.innerText || b.value || '')) send();
  }, true);
}
"""


def _install_capture(page, captured: dict, hooked: set) -> None:
    """Snapshot the form when the user clicks Submit. The binding can only be exposed once per tab,
    so do that once and register init scripts that re-hook every later page load in that tab."""
    if id(page) not in hooked:
        page.expose_function("__aaSnapshot", lambda data: captured.update(data or {}))
        page.add_init_script(f"window.__aaRead = {scan.READ_JS};")
        page.add_init_script(f"({CAPTURE_JS})();")
        hooked.add(id(page))
    # hook the document that's already loaded (no-op if the init script already did)
    page.evaluate(f"() => {{ window.__aaRead = {scan.READ_JS}; }}")
    page.evaluate(CAPTURE_JS)


_settle = sites._settle


AUTO = "auto"  # what the wait returns when the page moved on by itself


def _open_pages(ctx) -> list:
    return [p for p in ctx.pages if not p.is_closed()]


def wait_for_user(ctx, page, site: sites.Site, question, poll_ms: int = 800):
    """Show the "when you're done" prompt, but return AUTO as soon as the form moves to another
    step, page or tab, so the new page gets filled without you asking."""
    def sig(p):
        return (len(_open_pages(ctx)), site.step_signature(p) if not p.is_closed() else "")

    before = sig(page)
    fut = _pool.submit(question.ask)
    while not fut.done():
        try:
            (page if not page.is_closed() else _open_pages(ctx)[-1]).wait_for_timeout(poll_ms)
        except Exception:
            break  # browser closed: let the prompt answer
        if fut.done():
            break
        try:
            now = sig(page)
        except Exception:
            continue
        if now != before:
            _cancel_prompt(question)
            try:
                fut.result(timeout=5)
            except Exception:
                pass
            return AUTO
    return fut.result()


def _cancel_prompt(question) -> None:
    """End a questionary prompt that's running on the worker thread."""
    import time

    app = getattr(question, "application", None)

    def stop():
        try:
            app.exit(result=AUTO)
        except Exception:
            pass  # already answered

    for _ in range(50):
        loop = getattr(app, "loop", None)
        if loop is not None and getattr(app, "is_running", False):
            loop.call_soon_threadsafe(stop)
            return
        time.sleep(0.05)


def _pick_page(ctx, current, site: sites.Site | None = None):
    """Find the tab holding the form. Apply buttons often open the form in a new tab, so check
    every open tab (newest first) and use the first one with form fields."""
    site = site or sites.Site()
    pages = [p for p in reversed(ctx.pages) if not p.is_closed()]
    if current in pages:  # newest tabs first, then the one we were on
        pages.remove(current)
        pages.append(current)
    for p in pages:
        _settle(p)
        try:
            fields = site.scan(p)
            found = bool(fields) or site.needs_sign_in(p)
        except Exception:
            continue
        if found:
            return p, fields
    fallback = pages[0] if pages else current
    return fallback, []


def run(job: Job, resume: MasterResume | None, resume_file: Path, *, headless: bool = False,
        dry_run: bool = False, use_ai: bool = True, screenshot: Path | None = None,
        transcript_file: Path | None = None, ask_optional: bool = True,
        history: MasterResume | None = None, markup_dir: Path | None = None) -> Result:
    from playwright.sync_api import sync_playwright

    site = sites.for_job(job)
    url = site.form_url(job)
    app = Applier(job, resume, resume_file, interactive=not dry_run, use_ai=use_ai,
                  transcript_file=transcript_file, ask_optional=ask_optional, history=history)
    fill.trace = [] if markup_dir else None
    result = Result(url=url)
    profile_dir = config.home() / "browser"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile_dir), headless=headless or dry_run, viewport=None if not (headless or dry_run) else {"width": 1280, "height": 900},
            args=["--start-maximized"] if not (headless or dry_run) else [],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            with console.status("Opening the application form…"):
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                _settle(page, idle_ms=15_000)
                page = site.prepare(ctx, page)
            captured: dict = {}
            hooked: set = set()
            steps: list[tuple[list[Planned], dict]] = []  # earlier pages of a multi-page form
            plans: list[Planned] = []
            rescan = auto = False
            while True:
                with console.status("Reading the form…"):
                    if rescan:
                        page, fields = _pick_page(ctx, page, site)
                        # With no fields (a confirmation page) there's nothing to fill: keep waiting.
                        if fields or site.needs_sign_in(page):
                            try:
                                page.bring_to_front()
                            except Exception:
                                pass
                    sign_in = site.sign_in(page, app, dry_run)
                    if sign_in:
                        fields = []
                    else:
                        site.before_scan(page, app.history)
                        fields = site.scan(page)
                    site.enrich(job, fields, page)
                    for f in fields:
                        if f.kind in ("combobox", "listbox") and not f.options:
                            scan.load_combobox_options(page, f)
                if sign_in:
                    console.print(f"[bold yellow]{esc(sign_in)}[/bold yellow]")
                elif fields or not auto:
                    if not fields:
                        console.print("[yellow]" + (
                            "The site is checking that you're human. Solve it in the browser. If it still blocks you, "
                            f"close this and apply in your normal browser (`job open {job.id}`). Otherwise, "
                            if sites.is_challenge(page) else
                            "No form fields found on this page. If there's an Apply button or a sign-in, do that; ")
                            + "AutoApply fills the form when it appears.[/yellow]")
                    if plans:
                        steps.append((plans, dict(captured)))
                        captured.clear()
                    current = scan.read_values(page)
                    plans = app.plan(fields, current, site.known_values(fields, current, app))
                    app.draft_essays(plans)
                    app.ask_unknowns(plans)
                    with console.status("Filling in the form…"):
                        app.fill_all(page, plans)
                    app.pick_choices(page, plans)
                    result.plans = [p for st, _ in steps for p in st] + plans
                    console.print(app.summary(plans))

                if markup_dir:
                    try:
                        sites.workday.save_trace(markup_dir, fill.trace)
                        sites.workday.save_markup(page, markup_dir, site.step_signature(page).split("|")[1], resume)
                        console.print(f"[dim]Page structure saved in {esc(str(markup_dir))}[/dim]")
                    except Exception as e:
                        console.print(f"[yellow]Couldn't save the page structure: {esc(type(e).__name__)}[/yellow]")

                if dry_run:
                    if screenshot:
                        page.screenshot(path=str(screenshot), full_page=True)
                    return result

                if not sign_in and (fields or not auto):
                    todo = sum(1 for p in plans if p.needs_user or p.source == "failed")
                    console.print(
                        ("[bold yellow]" + f"{todo} field(s) outlined in orange need you. " + "[/bold yellow]" if todo else "")
                        + "Review everything in the browser, solve the CAPTCHA if one appears, and click "
                        "[bold]Next[/bold] / [bold]Submit[/bold] yourself. New pages are filled as they appear."
                    )
                try:
                    _install_capture(page, captured, hooked)
                except Exception:
                    pass
                choice = wait_for_user(ctx, page, site, questionary.select(
                    "When you're done:",
                    choices=[
                        questionary.Choice("✓ I submitted the application", value="done"),
                        questionary.Choice("↻ Re-scan the page and fill again (new questions)", value="rescan"),
                        questionary.Choice("✗ I didn't submit — close", value="quit"),
                    ],
                ))
                if choice in ("rescan", AUTO):
                    rescan, auto = True, choice == AUTO
                    if auto:
                        console.print("[dim]The page changed — reading it…[/dim]")
                    continue
                final = captured or (scan.read_values(page) if not page.is_closed() else {})
                app.learn_from_steps([*steps, (plans, final)])
                result.submitted = choice == "done"
                if any(p.key == "cover_letter" and p.filled for p in result.plans):
                    result.cover_letter = app.cover_file
                return result
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def record(job: Job, result: Result, resume_file: Path | None) -> None:
    if not result.submitted:
        return
    now = datetime.now(timezone.utc)
    with db.session() as s:
        j = s.get(Job, job.id)
        if j:
            j.status = "applied"
            s.add(j)
        s.add(Application(job_id=job.id, status="applied", resume_path=str(resume_file) if resume_file else None,
                          cover_letter_path=str(result.cover_letter) if result.cover_letter else None,
                          notes=f"Applied via AutoApply at {result.url}", created_at=now, updated_at=now))
        s.commit()
