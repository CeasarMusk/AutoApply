"""A cover letter tailored to one job: AI draft from the resume + posting, checked, then laid out as a PDF.

The text is kept next to the PDF (`cover_letter.txt`), so it can be edited and is reused next time.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from jinja2 import Environment
from pydantic import BaseModel, Field

from .. import config
from ..llm import LLM, LLMError
from ..models import Job, MasterResume
from ..resume.render import STYLES, _link_text, _pages
from ..resume.tailor import _numbers, _special_terms, _vocab

COVER_RE = re.compile(r"cover[ _-]?letter|letter of (interest|motivation)|motivation letter", re.I)


class CoverLetter(BaseModel):
    paragraphs: list[str] = Field(description="The body, 3-4 paragraphs, without greeting or sign-off")


SYSTEM = """\
You write the body of a cover letter for the applicant, in their voice (first person).
Rules:
- Use only facts from the resume. Never invent experience, numbers, employers, tools or skills. If the
  job wants something the resume doesn't show, don't claim it: write about the closest real experience.
- Never use a number that isn't in the resume (not the posting's years of experience or pay either).
- Be specific to this company and role: say what in the posting draws the applicant and connect it to
  two or three concrete things they did. No filler, flattery, clichés, or retelling the whole resume.
- 200-300 words in 3-4 short paragraphs. Plain text: no markdown, greeting, sign-off, address or date.
"""


def folder(job: Job) -> Path:
    return config.job_dir(job.id, job.company)


def paths(job: Job, resume: MasterResume) -> tuple[Path, Path]:
    """(PDF, text) of this job's cover letter."""
    name = re.sub(r"[^A-Za-z0-9]+", "_", resume.contact.name or "").strip("_")
    return folder(job) / f"{name + '_' if name else ''}Cover_Letter.pdf", folder(job) / "cover_letter.txt"


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9+#]+", text)}


def body(text: str) -> str:
    """The letter without its greeting and sign-off."""
    return re.sub(r"(?m)^(Dear|To|Hello|Hi)\b.*,$|^(Sincerely|Best regards|Regards),[\s\S]*", "", text).strip()


def check(body: str, resume: MasterResume, job: Job) -> tuple[list[str], list[str]]:
    """(invented, posting_only). invented: numbers not in the resume, and names found in neither the resume nor
    the posting. posting_only: names only the posting has; fine to mention, but not to claim as experience."""
    facts = resume.model_copy(deep=True)
    facts.contact = type(facts.contact)(name=facts.contact.name)  # a phone number is no source for figures
    resume_text = yaml.safe_dump(facts.model_dump(mode="json", exclude_none=True), allow_unicode=True)
    mine = _words(resume_text) | _vocab(resume) | {"i"}
    posting = _words(f"{job.company} {job.title} {job.location or ''} {job.description or ''}")
    company = _words(f"{job.company} {job.title}")
    invented = sorted(_numbers(body) - _numbers(resume_text))
    posting_only = []
    for term in dict.fromkeys(_special_terms(body)):
        new = _words(term) - mine
        if not new or re.fullmatch(r"[\d.,/+]+", term):  # numbers are checked above
            continue
        if not new <= posting:
            invented.append(term)
        elif not new <= company:
            posting_only.append(term)
    return invented, posting_only


def draft(job: Job, resume: MasterResume, llm: LLM | None = None) -> str:
    """The letter's full text. Raises LLMError if the AI keeps adding things that aren't on the resume."""
    llm = llm or LLM()
    resume_text = yaml.safe_dump(resume.model_dump(mode="json", exclude_none=True), sort_keys=False, allow_unicode=True)
    content = (
        f"<resume>\n{resume_text}\n</resume>\n\n"
        f"<job company=\"{job.company}\" title=\"{job.title}\">\n{(job.description or '')[:12000]}\n</job>"
    )
    ask, invented = content, []
    for _ in range(2):
        letter = llm.parse(task="cover_letter", system=SYSTEM, content=ask, output_format=CoverLetter,
                           effort="medium", max_tokens=4000)
        paragraphs = [re.sub(r"\s+", " ", p).strip() for p in letter.paragraphs if p.strip()]
        written = "\n\n".join(paragraphs)
        if not written:
            raise LLMError("the AI returned an empty letter")
        invented, _ = check(written, resume, job)
        if not invented:
            return f"Dear {job.company} Hiring Team,\n\n{written}\n\nSincerely,\n{resume.contact.name or ''}".strip()
        ask = (f"{content}\n\n<previous_draft>\n{written}\n</previous_draft>\n\nThat draft used things that aren't in the "
               f"resume: {', '.join(invented)}. Write it again without them.")
    raise LLMError(f"the draft kept adding things that aren't on your resume: {', '.join(invented)}")


TEMPLATE = """\
<!doctype html>
<html><head><meta charset="utf-8"><title>{{ c.name }} Cover Letter</title>
<style>
  @page { size: Letter; margin: {{ s.margin + 0.35 }}in; }
  body { font-family: "Helvetica Neue", Helvetica, Arial, "Liberation Sans", sans-serif;
         font-size: {{ s.font + 0.5 }}pt; line-height: {{ s.lh + 0.2 }}; color: #111; margin: 0; }
  h1 { font-size: {{ s.font * 2 }}pt; margin: 0 0 2pt; text-align: center; letter-spacing: .5pt; }
  .contact { text-align: center; font-size: {{ s.font - 0.5 }}pt; color: #333; margin-bottom: 20pt; }
  .contact span + span::before { content: "  |  "; color: #999; }
  p { margin: 0 0 {{ s.gap * 2 }}pt; white-space: pre-line; }
</style></head>
<body>
<h1>{{ c.name }}</h1>
<div class="contact">
  {%- for part in contact %}<span>{{ part }}</span>{% endfor -%}
</div>
{% for p in paragraphs %}<p>{{ p }}</p>
{% endfor %}
</body></html>
"""

_template = Environment(autoescape=True).from_string(TEMPLATE)


def to_html(text: str, resume: MasterResume, style: dict | None = None) -> str:
    c = resume.contact
    contact = [x for x in (c.location, c.phone, c.email) if x] + [_link_text(l.url) for l in c.links]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return _template.render(c=c, contact=contact, paragraphs=paragraphs, s=style or STYLES[0])


def save(text: str, job: Job, resume: MasterResume) -> Path:
    """Write the letter's text and PDF. Uses its own browser, so call it outside Playwright's event loop."""
    from playwright.sync_api import sync_playwright

    pdf, txt = paths(job, resume)
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            for style in STYLES:  # tighten until it fits one page; a longer letter of yours is left whole
                page.set_content(to_html(text, resume, style), wait_until="load")
                data = page.pdf(format="Letter", print_background=True, prefer_css_page_size=True)
                if _pages(data) <= 1:
                    break
        finally:
            browser.close()
    pdf.write_bytes(data)
    txt.write_text(text.strip() + "\n")
    return pdf


def saved(job: Job, resume: MasterResume) -> str | None:
    pdf, txt = paths(job, resume)
    return txt.read_text().strip() if pdf.is_file() and txt.is_file() else None
