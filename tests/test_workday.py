"""The Workday adapter, against hand-written pages with Workday's structure and fake data."""

import re
from pathlib import Path

import pytest

from autoapply.apply import fill, scan, sites
from autoapply.apply.accounts import Accounts
from autoapply.apply.answers import AnswerStore, standard_key
from autoapply.apply.runner import Applier
from autoapply.apply.sites.workday import Workday, save_markup
from autoapply.cli_apply import work_history
from autoapply.models import Education, Job, Link

from .conftest import sample_resume

URL = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/Dev_R1"
SITE = "acme.wd5.myworkdayjobs.com/acme"
W = Workday()


@pytest.fixture(scope="module")
def browser():
    pw_mod = pytest.importorskip("playwright.sync_api")
    with pw_mod.sync_playwright() as pw:
        try:
            b = pw.chromium.launch()
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        yield b
        b.close()


def _page(step: str, body: str) -> str:
    return f"""<header><button aria-haspopup="listbox">English</button></header>
<ol data-automation-id="progressBar"><li data-automation-id="progressBarActiveStep"><label>current step 2 of 7</label><label>{step}</label></li></ol>
<script>window.clicked = [];
document.addEventListener('click', e => {{ const b = e.target.closest('button, a, input[type=checkbox]'); if (b) clicked.push(b.id || b.innerText); }}, true);</script>
<main>{body}</main>"""


def _open(browser, html, url=URL + "/apply/applyManually"):
    page = browser.new_page()
    page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html"))
    page.goto(url)
    return page


CREATE = _page("Create Account/Sign In", """
<label for=e>Email Address*</label><input id=e data-automation-id=email type=text>
<label for=p>Password*</label><input id=p data-automation-id=password type=password>
<label for=v>Verify New Password*</label><input id=v data-automation-id=verifyPassword type=password>
<input id=consent type=checkbox data-automation-id=createAccountCheckbox><label for=consent>I agree</label>
<button id=create data-automation-id=createAccountSubmitButton>Create Account</button>
<button id=toSignIn data-automation-id=signInLink>Sign In</button>""")
SIGNIN = _page("Create Account/Sign In", """
<label for=e>Email Address*</label><input id=e data-automation-id=email type=text>
<label for=p>Password*</label><input id=p data-automation-id=password type=password>
<button id=signin data-automation-id=signInSubmitButton>Sign In</button>""")

DROPDOWN_JS = """<script>
document.querySelectorAll('main button[aria-haspopup=listbox]').forEach(b => {
  const close = () => { const l = document.getElementById('pop'); if (l) l.remove(); };
  b.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  b.addEventListener('click', () => { close(); const ul = document.createElement('ul'); ul.id = 'pop'; ul.setAttribute('role', 'listbox');
    b.setAttribute('aria-controls', 'pop');
    ['Select One', ...b.dataset.opts.split('|')].forEach(t => { const li = document.createElement('li'); li.setAttribute('role', 'option'); li.textContent = t;
      li.onclick = () => { b.textContent = t; close(); }; ul.append(li); });
    document.body.append(ul); });
});
const closeRes = () => { const l = document.getElementById('res'); if (l) l.remove(); };
document.addEventListener('keydown', e => { if (e.key === 'Enter') { clicked.push('ENTER'); if (e.target.id === 'sk') e.target.parentElement.querySelector('[data-automation-id=promptIcon]').click(); }
  if (e.key === 'Escape') closeRes(); });
document.addEventListener('click', e => {
  const icon = e.target.closest('[data-automation-id=promptIcon]'); if (!icon) return;
  const box = icon.parentElement, i = box.querySelector('input'), cats = JSON.parse(i.dataset.cats || '{}');
  const show = list => { closeRes(); const d = document.createElement('div'); d.id = 'res';
    list.forEach(t => { const o = document.createElement('div'); o.setAttribute('role', 'option'); o.innerHTML = '<p data-automation-id="promptOption">' + t + '</p>';
      o.onclick = () => { if (cats[t]) return show(cats[t]);
        const s = document.createElement('div'); s.dataset.automationId = 'selectedItem'; s.setAttribute('role', 'option'); s.innerHTML = o.innerHTML;
        box.append(s); const n = i.cloneNode(); [...n.attributes].filter(a => a.name.startsWith('data-aa')).forEach(a => n.removeAttribute(a.name)); n.value = ''; i.replaceWith(n); closeRes(); };
      d.append(o); }); document.body.append(d); };
  setTimeout(() => show([...i.dataset.opts.split('|'), ...Object.values(cats).flat()].filter(t => t.toLowerCase().includes(i.value.toLowerCase()))), 200);
});</script>"""

INFO = _page("My Information", """
<div data-automation-id="formField-source"><label for=src>How Did You Hear About Us?*</label>
  <div data-automation-id=multiSelectContainer><input id=src data-opts="LinkedIn|LinkedIn Ads Partner|Job Board" data-cats='{"Job Board":["Indeed","Monster"]}' ><span data-automation-id=promptIcon>?</span></div></div>
<div data-automation-id="formField-country"><label for=c>Country*</label><button id=c aria-haspopup=listbox data-opts="Canada|United States of America">United States of America</button></div>
<div data-automation-id="formField-state"><label for=st>State*</label><button id=st aria-haspopup=listbox data-opts="Ohio|Texas">Select One</button><input type=text tabindex=-1></div>
<div data-automation-id="formField-phoneType"><label for=pt>Phone Device Type*</label><button id=pt aria-haspopup=listbox data-opts="Home|Mobile">Select One</button></div>
<div data-automation-id="formField-countryPhoneCode"><label for=pc>Country Phone Code*</label>
  <div data-automation-id=multiSelectContainer><input id=pc data-opts="United States of America (+1)|United States Minor Outlying Islands (+1)"><span data-automation-id=promptIcon>?</span></div></div>
<div data-automation-id="formField-phoneNumber"><label for=pn>Phone Number*</label><input id=pn type=text></div>
<div data-automation-id="formField-extension"><label for=px>Phone Extension</label><input id=px type=text></div>
<button id=next data-automation-id=pageFooterNextButton>Save and Continue</button>""" + DROPDOWN_JS)

EXPERIENCE = _page("My Experience", """
<div role=group aria-labelledby=wh><h3 id=wh>Work Experience</h3><div id=work></div><button onclick="add('work')">Add</button></div>
<div role=group aria-labelledby=eh><h3 id=eh>Education</h3><div id=edu></div><button onclick="add('edu')">Add</button></div>
<div role=group aria-labelledby=lh><h3 id=lh>Languages</h3><button id=lang>Add</button></div>
<div role=group aria-labelledby=rh><h3 id=rh>Resume/CV</h3><div data-automation-id="formField-"><label>Upload a file (5MB max)</label><input id=up type=file></div></div>
<div role=group aria-labelledby=ch><h3 id=ch>Cover Letter</h3><div data-automation-id="formField-"><label>Upload a file (5MB max)</label><input id=cl type=file></div></div>
<div role=group aria-labelledby=sh><h3 id=sh>Skills</h3><div data-automation-id=formField-skills><label for=sk>Type to Add Skills</label>
  <div data-automation-id=multiSelectContainer><input id=sk data-opts="Go (Programming Language)|Go-to-Market|Python (Programming Language)|JavaScript|Java Servlets"><span data-automation-id=promptIcon>?</span></div></div></div>
<div role=group aria-labelledby=ws><h3 id=ws>Websites</h3><div id=web></div><button onclick="add('web')">Add</button></div>
<button id=next data-automation-id=pageFooterNextButton>Save and Continue</button>
<script>
const date = (n, l, p) => `<div data-automation-id="formField-${n}"><label>${l}*</label><div data-automation-id=dateInputWrapper>
  ${p.map(x => `<input data-automation-id="dateSection${x}-input" role=spinbutton style="width:40px">`).join('/')}</div></div>`;
const F = {
  work: ['Work Experience', n => `<div data-automation-id=formField-jobTitle><label for=t${n}>Job Title*</label><input id=t${n} type=text required></div>
    <div data-automation-id=formField-companyName><label for=c${n}>Company*</label><input id=c${n} type=text></div>
    <div data-automation-id=formField-location><label for=l${n}>Location</label><input id=l${n} type=text></div>
    <div data-automation-id=formField-currentlyWorkHere><input id=w${n} type=checkbox><label for=w${n}>I currently work here</label></div>
    ${date('startDate', 'From', ['Month', 'Year'])}${date('endDate', 'To', ['Month', 'Year'])}
    <div data-automation-id=formField-roleDescription><label for=d${n}>Role Description</label><textarea id=d${n}></textarea></div>`],
  edu: ['Education', n => `<div data-automation-id=formField-schoolName><label for=s${n}>School or University*</label><input id=s${n} type=text></div>
    ${date('lastYearAttended', 'To (Actual or Expected)', ['Year'])}`],
  web: ['Websites', n => `<div data-automation-id=formField-url><label for=u${n}>URL*</label><input id=u${n} type=text></div>`]};
function add(k) { const box = document.getElementById(k), n = box.children.length + 1, d = document.createElement('div');
  d.setAttribute('role', 'group'); d.setAttribute('aria-labelledby', k + n); d.innerHTML = `<h4 id=${k + n}>${F[k][0]} ${n}</h4>` + F[k][1](n); box.append(d); }
// like the real site: a text field is rebuilt after you leave it
document.addEventListener('focusout', e => { const i = e.target; if (i.type !== 'text' || !i.id || i.id === 'sk' || !i.isConnected) return; const n = i.cloneNode(); n.value = i.value;
  [...n.attributes].filter(a => a.name.startsWith('data-aa')).forEach(a => n.removeAttribute(a.name)); setTimeout(() => i.replaceWith(n), 0); });
</script>""" + DROPDOWN_JS)

SELF_ID = _page("Self Identify", """
<div data-automation-id="formField-name"><label for=n>Name*</label><input id=n type=text></div>
<div data-automation-id="formField-dateSignedOn"><label>Date*</label><div data-automation-id=dateInputWrapper>
  <input data-automation-id=dateSectionMonth-input><input data-automation-id=dateSectionDay-input><input data-automation-id=dateSectionYear-input></div></div>
<div data-automation-id="formField-disabilityStatus"><fieldset><legend>Please check one of the boxes below:*</legend>
  <input type=checkbox id=d1><label for=d1>Yes, I have a disability, or have had one in the past</label>
  <input type=checkbox id=d2><label for=d2>No, I do not have a disability and have not had one in the past</label>
  <input type=checkbox id=d3><label for=d3>I do not want to answer</label></fieldset></div>
<input type=checkbox id=terms required><label for=terms>I consent to the terms and conditions*</label>
<button id=next data-automation-id=pageFooterNextButton>Save and Continue</button>""")


def _app(resume=None, store=None, **kw):
    job = Job(source="workday", external_id="1", company="Acme", title="Dev", url=URL, dedupe_key="x")
    return Applier(job, resume or sample_resume(), Path("/tmp/resume.pdf"), interactive=False, use_ai=False,
                   store=store or AnswerStore(), **kw)


def _fill(page, app):
    assert W.sign_in(page, app) is None
    W.before_scan(page, app.history)
    fields = W.scan(page)
    for f in fields:
        if f.kind == "listbox":
            scan.load_combobox_options(page, f)
    now = scan.read_values(page)
    plans = app.plan(fields, now, W.known_values(fields, now, app))
    app.fill_all(page, plans)
    return {p.field.label: p for p in plans}


# -- routing ---------------------------------------------------------------------


def test_routes_and_form_url():
    job = Job(source="workday", external_id="1", company="A", title="T", url=URL, dedupe_key="x")
    assert isinstance(sites.for_job(job), Workday)
    job.source = "github"
    assert isinstance(sites.for_job(job), Workday)
    want = URL + "/apply/applyManually"
    for tail in ("", "/apply", "/apply/autofillWithResume", "/apply/applyManually"):
        job.url = URL + tail + "?source=x"
        assert W.form_url(job) == want + "?source=x"
    assert sites.describe("workday") == ("Workday", False)


def test_security_check_is_a_challenge(browser):
    page = _open(browser, "<div data-automation-id=cloudflare_error></div>")
    assert sites.is_challenge(page)
    page.close()


def test_blank_page_is_explained(browser, monkeypatch):
    monkeypatch.setattr(W, "_wait_for_form", lambda page: W._state(page))
    page = _open(browser, "<header>Sign In</header><div id=mainContent></div>")
    assert "form didn't load" in W.sign_in(page, _app()) and Accounts.load().items == {}
    page.close()


# -- account ----------------------------------------------------------------------


def _clicked(page):
    return page.evaluate("clicked")


def test_create_account_then_sign_in(browser):
    page = _open(browser, CREATE)
    msg = W.sign_in(page, _app())
    pw = Accounts.load().password(SITE)
    assert page.input_value("#e") == "alex@example.com"
    assert page.input_value("#p") == page.input_value("#v") == pw and len(pw) == 20
    assert pw not in msg and "Create Account" in msg
    assert _clicked(page) == [] and not page.is_checked("#consent")
    assert W.scan(page) == [] and pw not in str(scan.read_values(page))
    page.close()

    # Sign-up abandoned: the same password is used again
    page = _open(browser, CREATE)
    W.sign_in(page, _app())
    assert page.input_value("#p") == pw
    page.close()

    page = _open(browser, SIGNIN)
    W.sign_in(page, _app())
    assert page.input_value("#p") == pw and _clicked(page) == []
    page.close()

    page = _open(browser, INFO)
    assert W.sign_in(page, _app()) is None
    assert Accounts.load().get(SITE).state == "confirmed"
    page.close()

    page = _open(browser, CREATE)
    assert "already have an account" in W.sign_in(page, _app()) and page.input_value("#p") == ""
    page.close()


def test_account_email_is_valid_and_follows_corrections(browser):
    store = AnswerStore({"standard": {"email": "Mr."}})
    page = _open(browser, CREATE)
    W.sign_in(page, _app(store=store))
    assert page.input_value("#e") == "alex@example.com"
    page.fill("#e", "other@example.com")
    page.evaluate("document.querySelector('[data-automation-id=progressBarActiveStep] label:last-of-type').textContent = 'My Information';"
                  "document.querySelector('main').innerHTML = '<div data-automation-id=formField-x></div>'")
    assert W.sign_in(page, _app(store=store)) is None
    assert Accounts.load().get(SITE).email == "other@example.com"
    page.close()


def test_password_only_goes_to_its_own_site(browser):
    Accounts.load().set(SITE, "alex@example.com", "Secret-123")
    for url in ("https://other.wd5.myworkdayjobs.com/Careers/job/x", "http://acme.wd5.myworkdayjobs.com/Careers/job/x"):
        page = _open(browser, SIGNIN, url)
        W.sign_in(page, _app())
        assert page.input_value("#p") == ""
        page.close()


def test_dry_run_makes_no_account(browser):
    page = _open(browser, CREATE)
    assert "dry run" in W.sign_in(page, _app(), dry_run=True)
    assert page.input_value("#p") == "" and Accounts.load().items == {}
    page.close()


def test_typed_password_is_kept(browser):
    page = _open(browser, SIGNIN)
    Accounts.load().set(SITE, "alex@example.com", "Secret-123")
    page.fill("#p", "mine")
    W.sign_in(page, _app())
    assert page.input_value("#p") == "mine"
    page.close()


# -- fields ------------------------------------------------------------------------


@pytest.mark.parametrize("label,key", [("Phone Number", "phone"), ("Mobile number", "phone"), ("Phone Extension", None),
                                       ("Phone Device Type", None), ("Country Phone Code", "country")])
def test_phone_labels(label, key):
    assert standard_key(label) == key


def test_my_information(browser):
    r = sample_resume()
    r.contact.phone = "+1 555-010-0199"
    store = AnswerStore({"standard": {"how_heard": "LinkedIn", "country": "United States", "state": "Texas"}})
    page = _open(browser, INFO)
    plans = _fill(page, _app(r, store))
    now = scan.read_values(page)
    got = {label: now[p.field.aa] for label, p in plans.items()}
    assert got == {"How Did You Hear About Us?": "LinkedIn", "Country": "United States of America", "State": "Texas",
                   "Phone Device Type": "", "Country Phone Code": "United States of America (+1)",
                   "Phone Number": "555-010-0199", "Phone Extension": ""}
    assert plans["Phone Device Type"].needs_user and plans["Phone Device Type"].field.options[-1] == "Mobile"
    assert "outline" in (page.locator("#pt").locator("..").get_attribute("style") or "")
    assert "ENTER" not in _clicked(page) and "next" not in _clicked(page)
    page.close()


def test_prompt_takes_no_near_misses(browser):
    page = _open(browser, INFO)
    f = next(f for f in W.scan(page) if f.id == "src")
    with pytest.raises(fill.FillError):
        fill.fill(page, f, "LinkedOut")
    assert scan.read_values(page)[f.aa] == ""
    page.close()
    schools = ["University of Texas at Dallas", "University of Texas at Austin"]
    assert fill.exact_option("University of Texas at Austin", schools) == 1
    assert fill.exact_option("University of Texas", schools, loose=True) is None
    assert fill.exact_option("State University", ["Ohio State University"]) is None
    assert fill.exact_option("University of Texas at Houston", schools) is None


def test_no_match_offers_the_sites_options_and_remembers(browser, monkeypatch):
    from autoapply.apply import runner

    asked = []

    def pick(q, options, pinned=None):
        asked.append(options)
        return options[-1]
    monkeypatch.setattr(runner.picker, "select", pick)
    monkeypatch.setattr(runner, "ask", lambda q: q)
    store = AnswerStore({"standard": {"how_heard": "Job Board", "country": "United States", "state": "Texas"}})
    for expected in ([["Indeed", "Monster"]], []):  # second application: remembered, not asked
        asked.clear()
        page = _open(browser, INFO)
        app = _app(store=store)
        plans = _fill(page, app)
        app.interactive = True
        app.pick_choices(page, list(plans.values()))
        p = plans["How Did You Hear About Us?"]
        assert asked == expected and scan.read_values(page)[p.field.aa] == "Monster"
        page.close()


def test_loading_step_is_not_sign_in(browser):
    page = _open(browser, CREATE.replace("Create Account/Sign In", "My Information") + "<div data-automation-id=applyFlowLoadingPage></div>")
    s = W._state(page)
    assert s["form"] == "" and not s["fields"] and not W.needs_sign_in(page)
    page.close()


VIRTUAL = _page("My Experience", """
<div data-automation-id=formField-fieldOfStudy><label for=fos>Field of Study</label>
  <div data-automation-id=multiSelectContainer><input id=fos><span data-automation-id=promptIcon>?</span></div></div>
<script>
// 300 rows, but only the ones in view exist; the search returns them in the same kind of list
const ALL = Array.from({length: 300}, (_, i) => 'Field ' + String(i).padStart(3, '0')); ALL[250] = 'Computer Science'; ALL[251] = 'Computer Science Education';
const input = document.getElementById('fos'), H = 20;
document.querySelector('[data-automation-id=promptIcon]').onclick = () => {
  const old = document.getElementById('list'); if (old) old.remove();
  const q = window.searchWorks ? input.value.toLowerCase() : '', rows = ALL.filter(t => t.toLowerCase().includes(q));
  const d = document.createElement('div'); d.id = 'list'; d.style = 'height:280px;width:300px;overflow-y:auto;position:relative';
  const inner = document.createElement('div'); inner.style = `height:${rows.length * H}px;position:relative`; d.append(inner);
  const draw = () => { inner.innerHTML = ''; const s = Math.floor(d.scrollTop / H);
    rows.slice(s, s + 14).forEach((t, k) => { const o = document.createElement('div'); o.setAttribute('role', 'option'); o.style = `position:absolute;top:${(s + k) * H}px;height:${H}px`;
      o.innerHTML = '<p style="margin:0" data-automation-id=promptOption>' + t + '</p>';
      o.onclick = () => { const p = document.createElement('div'); p.dataset.automationId = 'selectedItem'; p.textContent = t; input.parentElement.append(p); d.remove(); }; inner.append(o); }); };
  d.onscroll = draw; document.body.append(d); draw(); };
</script>""")


@pytest.mark.parametrize("search_works", [False, True])
def test_long_lists_are_read_past_the_visible_rows(browser, search_works):
    page = _open(browser, VIRTUAL)
    page.evaluate("w => { window.searchWorks = w; }", search_works)
    f = next(f for f in W.scan(page) if f.id == "fos")
    with pytest.raises(fill.NoMatch) as e:
        fill.fill(page, f, "Astrology")
    assert len(e.value.options) == 300 and "Field 299" in e.value.options
    fill.fill(page, f, "Computer Science")
    assert scan.read_values(page)[f.aa] == "Computer Science"
    page.close()


TYPEAHEAD = _page("My Experience", """
<div data-automation-id=formField-skills><label for=sk>Type to Add Skills</label>
  <div data-automation-id=multiSelectContainer><input id=sk></div></div>
<script>
// Like the real Skills box: typing only shows "No Items."; Enter searches, and that stays up until the slow answer comes
const input = document.getElementById('sk'), box = input.parentElement; let latest = 0;
const drop = id => { const e = document.getElementById(id); if (e) e.remove(); };
input.addEventListener('keydown', e => { if (e.key === 'Enter') { clicked.push('ENTER'); search(); } if (e.key === 'Escape') drop('list'); });
const show = rows => { drop('list'); const d = document.createElement('div'); d.id = 'list';
    rows.forEach(t => { const o = document.createElement('div'); o.setAttribute('role', 'option'); o.innerHTML = '<input type=checkbox><p data-automation-id=promptOption>' + t + '</p>';
      o.onclick = () => pick(t); d.append(o); });
    if (!rows.length) d.innerHTML = '<div role=option><div data-automation-id=promptOption>No Items.</div></div>'; document.body.append(d); };
const pick = t => { const s = document.createElement('div'); s.dataset.automationId = 'selectedItem'; s.innerHTML = t + '<span data-automation-id=DELETE_charm style="display:inline-block;width:9px;height:9px"></span>';
  s.lastChild.onclick = () => s.remove(); box.append(s); };
const search = async () => { const mine = ++latest; const rows = await (await fetch('/?q=' + encodeURIComponent(input.value))).json();
  if (mine !== latest) return; if (rows.length === 1) { drop('list'); pick(rows[0]); } else show(rows); };
input.addEventListener('input', () => { drop('clear'); if (!input.value) return; show([]);
  const c = document.createElement('span'); c.id = 'clear'; c.dataset.automationId = 'clearSearchButton'; c.textContent = 'x'; c.onclick = () => { input.value = ''; drop('clear'); }; box.append(c); });
</script>""")


def test_skills_wait_for_slow_results(browser, tmp_path):
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    from autoapply.apply.sites.workday import save_trace

    skills = ["Python (Programming Language)", "Python Scripting", "Docker (Software)", "TypeScript", "JavaScript", "TCP/IP", "Ruby on Rails"]
    delays = {"Python": 4.0}  # longer than the old fixed wait

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if q else "text/html; charset=utf-8")
            self.end_headers()
            if not q:
                self.wfile.write(TYPEAHEAD.encode())
                return
            time.sleep(delays.get(q, 0.8))
            self.wfile.write(json.dumps([s for s in skills if q.lower() in s.lower()]).encode())

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_page()
    page.goto(f"http://127.0.0.1:{server.server_port}/")
    fill.trace = []
    try:
        f = W.scan(page)[0]
        missed = fill.fill(page, f, ["Python", "Docker", "Underwater Welding", "Ruby", "TypeScript/JavaScript", "TCP/IP"])
        assert missed == ["Underwater Welding", "Ruby"]  # the site adds "Ruby on Rails" by itself: taken out again
        assert scan.read_values(page)[f.aa] == "Python (Programming Language) | Docker (Software) | TypeScript | JavaScript | TCP/IP"
        assert "ENTER" in _clicked(page)
        save_trace(tmp_path, fill.trace)
        log = (tmp_path / "search-boxes.jsonl").read_text()
        assert '"outcome": "picked"' in log and "clearSearchButton" in log
        assert not re.search("Python|Docker|Welding", log)
    finally:
        fill.trace = None
        page.close()
        server.shutdown()


def test_enter_is_never_pressed_where_it_could_submit(browser):
    for html in (TYPEAHEAD.replace("<main>", "<main><form onsubmit='clicked.push(1);return false'>").replace("</main>", "</form></main>"),
                 TYPEAHEAD.replace("formField-skills", "formField-other")):
        page = _open(browser, html)
        with pytest.raises(fill.FillError, match="yourself"):
            page.click("#sk")
            fill._enter_to_search(page.locator("#sk"))
        assert "ENTER" not in _clicked(page)
        page.close()


def _history():
    r = sample_resume()
    r.contact.links = [Link(label="GitHub", url="github.com/alex")]
    r.education = [Education(school="State University", start="2018", end="2022-05")]
    r.skills[0].items = ["Go", "Python", "Java"]
    r.experience[1].start, r.experience[1].end = "2021-05", "2021"
    return r


def test_experience_entries(browser, tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    app = _app(_history())
    app.resume_file = pdf
    page = _open(browser, EXPERIENCE)
    sig = W.step_signature(page)
    plans = _fill(page, app)
    now = scan.read_values(page)

    def got(label):
        return now[plans[label].field.aa]

    assert (got("Work Experience 1: Job Title"), got("Work Experience 1: Company")) == ("Backend Engineer", "Acme")
    assert (got("Work Experience 2: Job Title"), got("Work Experience 2: Company")) == ("Intern", "Initech")
    assert got("Work Experience 1: Location") == ""  # not the home city
    assert got("Work Experience 1: From") == "03/2022" and got("Work Experience 1: To") == ""
    assert got("Work Experience 1: I currently work here") == "Yes" and got("Work Experience 2: I currently work here") == ""
    assert "Built billing API in Go" in got("Work Experience 1: Role Description")
    assert got("Work Experience 2: From") == "05/2021"
    assert got("Work Experience 2: To") == "2021" and plans["Work Experience 2: To"].source == "failed"  # month not invented
    assert (got("Education 1: School or University"), got("Education 1: To (Actual or Expected)")) == ("State University", "2022")
    assert got("Websites 1: URL") == "https://github.com/alex"
    assert got("Resume/CV") == "[file]"
    assert "Cover Letter: Upload a file (5MB max)" in plans and page.evaluate("document.getElementById('cl').files.length") == 0
    assert got("Skills") == "Go (Programming Language) | Python (Programming Language)"
    assert "Java" in plans["Skills"].note and plans["Skills"].source == "resume"  # not "Java Servlets" or "JavaScript"
    assert W.step_signature(page) == sig
    assert "lang" not in _clicked(page) and "next" not in _clicked(page)
    assert app._changes(list(plans.values()), {**now, plans["Work Experience 1: Company"].field.aa: "Edited"}) == []

    _fill(page, app)
    assert page.locator("#work > div").count() == 2 and page.locator("#edu > div").count() == 1
    page.close()


def test_existing_entries_are_not_mixed(browser):
    page = _open(browser, EXPERIENCE)
    page.evaluate("add('work')")
    page.fill("#t1", "Barista")
    plans = _fill(page, _app(_history()))
    assert page.locator("#work > div").count() == 1
    assert page.input_value("#c1") == "" and plans["Work Experience 1: Company"].value is None
    page.close()


def test_work_history_uses_tailored_bullets(tmp_path):
    from autoapply.resume.tailor import Tailored

    master = sample_resume()
    for i, e in enumerate(master.experience):
        e.id = f"exp{i}"
    short = master.model_copy(deep=True)
    short.experience = short.experience[:1]
    short.skills[0].items = ["Go"]
    short.experience[0].bullets = short.experience[0].bullets[:1]
    assert work_history(master, tmp_path / "resume.pdf") is master
    (tmp_path / "tailored.yaml").write_text(Tailored(resume=short).to_yaml())
    out = work_history(master, tmp_path / "Resume.pdf")
    assert [len(e.bullets) for e in out.experience] == [1, 1] and out.skills == short.skills and len(master.experience[0].bullets) == 2


def test_self_identify(browser):
    page = _open(browser, SELF_ID)
    plans = _fill(page, _app(store=AnswerStore({"standard": {"disability": "No, I don't have a disability"}})))
    assert page.input_value("#n") == "Alex Rivera"
    assert [page.is_checked(f"#d{i}") for i in (1, 2, 3)] == [False, True, False]
    assert plans["Date"].source == "browser" and plans["I consent to the terms and conditions"].source == "browser"
    assert not page.is_checked("#terms")
    page.close()

    page = _open(browser, SELF_ID)  # never guessed without a saved answer
    assert _fill(page, _app())["Disability status"].value is None
    page.close()


def test_signature_follows_the_step(browser):
    page = _open(browser, INFO)
    sig = W.step_signature(page)
    page.fill("#pn", "1")
    assert W.step_signature(page) == sig
    page.evaluate("document.querySelector('[data-automation-id=progressBarActiveStep] label:last-of-type').textContent = 'My Experience'")
    assert W.step_signature(page) != sig
    page.close()


def test_saved_markup_has_no_answers(browser, tmp_path):
    r = sample_resume()
    page = _open(browser, INFO)
    _fill(page, _app(r, AnswerStore({"standard": {"how_heard": "LinkedIn", "state": "Texas"}})))
    page.evaluate("document.querySelector('main').insertAdjacentHTML('beforeend', '<p>Hi Alex, alex@example.com</p>')")
    save_markup(page, tmp_path / "m", "My Information", r)
    save_markup(page, tmp_path / "m", "Review", r)
    files = list((tmp_path / "m").glob("*.html"))
    assert [f.name for f in files] == ["01-my-information.html"]
    html = files[0].read_text()
    assert "formField-state" in html and "Phone Number" in html
    assert not re.search(r">Texas<|>LinkedIn<|555-0100|Alex|alex@", html)
    page.close()
