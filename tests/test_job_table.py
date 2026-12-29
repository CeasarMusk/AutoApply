"""Interactive job table: state, keys, and what the keys do to the database."""

from datetime import datetime, timezone

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from typer.testing import CliRunner

from autoapply import cli_jobs, db, job_table
from autoapply.jobs import queue as q
from autoapply.jobs.actions import JobActions
from autoapply.models import Job

UP, DOWN, END, ENTER, ESC = "\x1b[A", "\x1b[B", "\x1b[F", "\r", "\x1b"


def _seed():
    specs = [
        # company, title, location, remote, posted day, status, source
        ("Stripe", "Backend Engineer", "Austin, TX", False, 1, "new", "greenhouse"),
        ("Acme", "Data Engineer", "Remote", True, 9, "seen", "workday"),
        ("SAS", "Python Developer", "Cary, NC", False, 5, "applied", "lever"),
        ("Stripe", "Backend Engineer", "New York, NY", False, 1, "new", "greenhouse"),
    ]
    with db.session() as s:
        for i, (company, title, loc, remote, day, status, source) in enumerate(specs, 1):
            s.add(Job(source=source, external_id=str(i), company=company, title=title, location=loc, remote=remote,
                      posted_at=datetime(2026, 1, day, tzinfo=timezone.utc), status=status, url=f"https://example.com/{i}",
                      dedupe_key=str(i), match_score=90 - i))
        s.commit()


@pytest.fixture
def table():
    _seed()
    with db.session() as s:
        rows = cli_jobs.arrange([cli_jobs._row(s.get(Job, i), new=i in (1, 4)) for i in (1, 2, 3, 4)])
    for r in rows:
        r["full"] = r["source"] != "workday"
    return job_table.TableState(rows, "Test"), JobActions(rows)


def _status(i):
    with db.session() as s:
        return s.get(Job, i).status


def _queue():
    with db.session() as s:
        return [j.id for _, j in q.items(s)]


def _keys(table, *keys):
    state, actions = table
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        inp.send_text("".join(keys))
        return job_table.browse(state, actions, lambda r: ("facts", "text"))


def _shown(state):
    return [r["id"] for r in state.visible()]


# -- state -------------------------------------------------------------------


def test_filter_sort_and_toggles(table):
    state, _ = table
    assert _shown(state) == [1, 2, 3]  # 4 is the same role as 1 in another city
    state.set_query("new york back")
    assert _shown(state) == [1]
    state.set_query("")
    state.cycle_sort()
    assert _shown(state) == [2, 3, 1]
    state.cycle_sort()
    assert _shown(state) == [2, 3, 1]  # Acme, SAS, Stripe
    state.cycle_sort()
    for name, want in [("remote", [2]), ("new", [1]), ("full", [1, 3]), ("unapplied", [1, 2])]:
        state.toggle(name)
        assert _shown(state) == want
        state.toggle(name)


def test_cursor_follows_its_job_and_survives_removal(table):
    state, actions = table
    state.move(1)
    state.cycle_sort()
    assert state.current()["id"] == 2 and state.idx == 0
    state.sort = "match"
    actions.ignore(state.targets())
    assert state.current()["id"] == 3  # the next row takes its place
    state.set_query("zzz")
    assert state.current() is None and state.targets() == []


def test_checks_survive_a_filter(table):
    state, _ = table
    state.toggle_check()
    state.set_query("acme")
    assert [r["id"] for r in state.targets()] == [1]


def test_scrolls_to_keep_cursor_on_screen(table):
    state, _ = table
    state.page = 2
    state.move(2)
    state.sync()
    assert state.top == 1


def test_empty_table():
    state = job_table.TableState([], "Empty")
    state.move(1)
    state.toggle_check()
    assert state.targets() == []


@pytest.mark.parametrize("width", [40, 80, 100, 200])
def test_rows_fill_the_width_exactly(table, width):
    state, _ = table
    state.rows[0]["title"] = "日本語 エンジニア " * 20
    cols = job_table.columns(width)
    for r in state.rows:
        assert job_table._width(job_table.row_fragments(r, cols, True, True)) == width


def test_new_marker_outlasts_the_site_name_when_narrow(table):
    state, _ = table
    row = dict(state.rows[0], full=False, site="SmartRecruiters")
    text = lambda w: "".join(t for _, t in job_table._title_cell(row, w))  # noqa: E731
    assert "SmartRecruiters" in text(60)
    assert "SmartRecruiters" not in text(28) and " new" in text(28)


# -- keys --------------------------------------------------------------------


def test_enter_returns_highlighted_and_quit_returns_none(table):
    assert _keys(table, DOWN, ENTER) == 2
    assert _keys(table, "q") is None
    assert _keys(table, ESC) is None


def test_space_then_a_queues_all_checked(table):
    _keys(table, "  ", "aq")
    assert sorted(_queue()) == [1, 2]
    assert not table[0].checked


def test_letters_typed_in_the_filter_are_not_commands(table):
    assert _keys(table, "/sas", ENTER, ENTER) == 3
    assert _queue() == [] and _status(1) == "new"


def test_escape_clears_filter_before_leaving(table):
    assert _keys(table, "/acme", ENTER, ESC, "q") is None
    assert table[0].query == ""


def test_failed_action_keeps_the_table_open(table, monkeypatch):
    messages = []  # the next key press clears the footer, so record what it showed

    class Recording(job_table.TableState):
        def __setattr__(self, name, value):
            if name == "message":
                messages.append(value)
            super().__setattr__(name, value)

    table[0].__class__ = Recording
    monkeypatch.setattr(table[1], "save", lambda rows: 1 / 0)
    assert _keys(table, "s", ENTER) == 1
    assert any("didn't work" in m for m in messages)
    assert table[0].message == ""


# -- database ----------------------------------------------------------------


def test_queue_toggle_and_undo(table):
    state, actions = table
    row = state.rows[0]
    actions.toggle_queue([row])
    assert _queue() == [1] and row["queued"]
    actions.toggle_queue([row])
    assert _queue() == []
    actions.undo()
    assert _queue() == [1]
    actions.undo()
    assert _queue() == [] and actions.undo() == "Nothing to undo."


def test_ignore_covers_every_copy_and_undo_restores(table):
    state, actions = table
    row = state.rows[0]
    actions.toggle_queue([row])
    actions.ignore([row])
    assert (_status(1), _status(4), _queue()) == ("ignored", "ignored", [])
    assert 1 not in _shown(state)
    assert "1 job" in actions.undo()
    assert (_status(1), _status(4), _queue()) == ("new", "new", [1])


def test_applied_jobs_are_protected(table):
    state, actions = table
    row = state.rows[2]
    for act in (actions.save, actions.ignore, actions.toggle_queue):
        act([row])
    assert _status(3) == "applied" and _queue() == []


def test_undo_leaves_a_job_applied_to_since(table):
    state, actions = table
    actions.save([state.rows[0]])
    cli_jobs._set_status(1, "applied")
    actions.undo()
    assert _status(1) == "applied"


def test_summary_is_net(table):
    state, actions = table
    actions.save([state.rows[0]])
    actions.undo()
    assert actions.summary() == ""
    actions.toggle_queue(state.rows[:2])
    assert actions.summary() == "2 queued"


# -- commands ----------------------------------------------------------------


def test_jobs_prints_when_not_a_terminal_or_plain(monkeypatch):
    from autoapply.cli import app

    _seed()
    opened = []
    monkeypatch.setattr(cli_jobs, "_browse", lambda rows, title, **kw: opened.append(len(rows)))
    assert "Acme" in CliRunner().invoke(app, ["jobs"]).output
    monkeypatch.setattr(cli_jobs, "_interactive", lambda: True)
    assert "Acme" in CliRunner().invoke(app, ["jobs", "--plain"]).output
    assert opened == []
    CliRunner().invoke(app, ["jobs"])
    assert opened == [3]


def test_browse_runs_menu_then_reopens(table, monkeypatch, capsys):
    picks = iter([1, None])
    monkeypatch.setattr(job_table, "browse", lambda *a: next(picks))
    monkeypatch.setattr(cli_jobs, "_ask", lambda question: "queue")
    with create_app_session(output=DummyOutput()):  # don't leave capsys's stdout in the shared session
        cli_jobs._browse(table[0].rows, "Test")
    assert _queue() == [1]
    assert "1 queued" in capsys.readouterr().out


def test_apply_from_menu_takes_it_out_of_the_queue(table, monkeypatch):
    from autoapply import cli_apply

    row = table[0].rows[0]
    table[1].toggle_queue([row])
    monkeypatch.setattr(cli_apply, "apply_one", lambda job: "applied")
    assert "Applied" in cli_jobs._apply_from_table(row)
    assert _queue() == []
