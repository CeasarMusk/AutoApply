"""Cover letters: drafting + fact check, the PDF, the menu; and Greenhouse's city box."""

import questionary
import pytest

from autoapply import config
from autoapply.apply import cover, fill, runner, scan
from autoapply.apply.answers import AnswerStore
from autoapply.apply.runner import Applier
from autoapply.llm import LLMError
from autoapply.models import Job

from .conftest import sample_resume
from .test_apply import browser  # noqa: F401  (fixture)

F = scan.Field
GOOD = ["I build backend services in Go at Acme, and I'm drawn to Coinbase's Site Reliability work.",
        "There I built the billing API and cut p99 latency by 40%."]


def _job():
    return Job(id=18, source="greenhouse", company_slug="coinbase", external_id="1", company="Coinbase",
               title="Site Reliability Engineer", url="x", dedupe_key="k",
               description="3+ years with Jamf and Terraform. Clear communication.")


class LLM:
    def __init__(self, *drafts):
        self.drafts, self.calls = list(drafts), []

    def parse(self, **kw):
        self.calls.append(kw)
        return cover.CoverLetter(paragraphs=self.drafts.pop(0))


def _app(tmp_path, **kw):
    return Applier(_job(), sample_resume(), tmp_path / "r.pdf", store=AnswerStore({}), **kw)


def test_check_flags_what_the_resume_does_not_say():
    r = sample_resume()
    assert cover.check("\n\n".join(GOOD), r, _job()) == ([], [])
    invented, posting_only = cover.check("I have 3 years with Jamf and Kubernetes.", r, _job())
    assert invented == ["3", "Kubernetes"] and posting_only == ["Jamf"]
    assert cover.check("Call 555 people.", r, _job())[0] == ["555"]  # the phone number isn't a fact


def test_draft_retries_once_then_gives_up():
    llm = LLM(["I know Kubernetes."], GOOD)
    text = cover.draft(_job(), sample_resume(), llm)
    assert "Kubernetes" in llm.calls[1]["content"] and "Terraform" in llm.calls[0]["content"]
    assert text.startswith("Dear Coinbase Hiring Team,\n\nI build") and text.endswith("Sincerely,\nAlex Rivera")
    assert cover.body(text) == "\n\n".join(GOOD)
    with pytest.raises(LLMError, match="Kubernetes"):
        cover.draft(_job(), sample_resume(), LLM(["I know Kubernetes."], ["I know Kubernetes."]))


def test_which_fields_are_cover_letters(tmp_path):
    app = _app(tmp_path, interactive=False)
    key = lambda *a, **kw: app.plan_field(F("a", *a, **kw)).key  # noqa: E731
    assert key("file", "Attach", True, id="cover_letter") == "cover_letter"
    assert key("textarea", "Cover Letter", True) == "cover_letter"
    assert app.plan_field(F("a", "file", "Resume and cover letter", True)).value == str(tmp_path / "r.pdf")
    assert app.plan_field(F("a", "textarea", "In a few words that are not in your cover letter, why us?", True)).source == "essay"


def test_menu_writes_one_and_uses_it_on_every_page(tmp_path, monkeypatch, browser):  # noqa: F811
    """`browser` keeps Playwright running on this thread, as in a real application."""
    from pypdf import PdfReader

    app = _app(tmp_path, llm=LLM(GOOD))
    picks = iter(["write", "use"])
    monkeypatch.setattr(runner, "ask", lambda q: next(picks))
    plans = app.plan([F("c", "file", "Cover Letter", False, id="cover_letter"), F("t", "textarea", "Cover letter", True)])
    app.ask_unknowns(plans)
    pdf = config.job_dir(18, "Coinbase") / "Alex_Rivera_Cover_Letter.pdf"
    assert (plans[0].source, plans[0].value) == ("file", str(pdf))
    assert plans[1].source == "ai" and plans[1].value.startswith("Dear Coinbase")
    pages = PdfReader(str(pdf)).pages
    assert len(pages) == 1 and "Site Reliability work" in pages[0].extract_text()
    assert app.plan_field(F("c2", "file", "Cover Letter", False)).value == str(pdf)  # not asked again
    assert app.store.learned == {}
    assert cover.saved(_job(), sample_resume()) == plans[1].value


def test_menu_skip_own_file_and_failed_draft(tmp_path, monkeypatch):
    field = F("c", "file", "Cover Letter", False)

    def run(app, *answers):
        it = iter(answers)
        monkeypatch.setattr(runner, "ask", lambda q: next(it))
        plans = app.plan([field])
        app.ask_unknowns(plans)
        return plans[0]

    app = _app(tmp_path)
    assert run(app, "skip").source == "skip" and app.plan_field(field).source == "skip"
    mine = tmp_path / "mine.pdf"
    mine.write_bytes(b"%PDF")
    assert run(_app(tmp_path), "file", "nope.pdf", "file", str(mine)).value == str(mine)
    bad = LLM(["I know Kubernetes."], ["I know Kubernetes."])
    assert run(_app(tmp_path, llm=bad), "write", "skip").source == "skip"  # back to the menu


def test_no_ai_means_no_write_option(tmp_path, monkeypatch):
    offered = []
    real = questionary.select
    monkeypatch.setattr(questionary, "select", lambda m, choices: offered.append([c.value for c in choices]) or real(m, choices=choices))
    monkeypatch.setattr(runner, "ask", lambda q: "skip")
    for use_ai in (True, False):
        app = _app(tmp_path, use_ai=use_ai)
        app.ask_unknowns(app.plan([F("c", "file", "Cover Letter", False)]))
    assert offered == [["write", "file", "skip"], ["file", "skip"]]


# Greenhouse: the phone widget's closed country list is always in the page; the city box is a
# react-select without a list until you type.
CITY = """
<form><div class="field"><label for="phone">Phone</label><input id="phone" type="tel">
  <div style="display:none"><ul id="iti" role="listbox"><li role="option">Afghanistan<span>+93</span></li><li role="option">United States<span>+1</span></li></ul></div></div>
 <div class="field"><label for="candidate-location">Location (City)*</label><div class="shell">
  <input id="candidate-location" role="combobox" aria-required="true" oninput="
    const m = document.getElementById('menu'); m.innerHTML = '';
    if (/^oviedo/i.test(this.value)) for (const t of ['Oviedo, Asturias, Spain', 'Oviedo, Florida, United States']) {
      const o = document.createElement('div'); o.setAttribute('role', 'option'); o.innerText = t;
      o.onclick = () => { this.value = t; m.innerHTML = ''; }; m.append(o); }">
  <div id="menu" role="listbox"></div></div></div></form>"""


def test_city_box_is_not_offered_phone_codes(browser, tmp_path):  # noqa: F811
    page = browser.new_page()
    page.set_content(CITY)
    city = next(f for f in scan.scan(page) if f.id == "candidate-location")
    scan.load_combobox_options(page, city)
    assert city.options == []
    app = Applier(_job(), None, tmp_path / "r.pdf", interactive=False,
                  store=AnswerStore({"standard": {"location": "Oviedo, Florida, United States"}}))
    p = app.plan_field(city)
    assert p.source == "saved"
    fill.fill(page, city, p.value)
    assert page.input_value("#candidate-location") == "Oviedo, Florida, United States"
    with pytest.raises(fill.FillError, match="no suggestion"):
        fill.fill(page, city, "Atlantis")
    page.close()
