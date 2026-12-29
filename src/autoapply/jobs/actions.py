"""What the interactive job table's keys do to the database: queue, save, ignore, undo.

Works on the table's row dicts (`cli_jobs._row`, after `arrange`): `id` is the main posting and `also`
the same role in other cities. Rows are updated in place so the table shows the change.
Jobs already applied to, or closed, are never re-marked or queued.
"""

from __future__ import annotations

import webbrowser

from sqlmodel import Session, col, select

from .. import config, db
from ..models import Job, QueueItem
from . import queue

LOCKED = ("applied", "closed")


def _ids(row: dict) -> list[int]:
    return [row["id"], *row["also"]]


def _jobs(n: int) -> str:
    return f"{n} job{'' if n == 1 else 's'}"


def _queued(s: Session) -> set[int]:
    return set(s.exec(select(QueueItem.job_id)).all())


def _statuses(s: Session) -> dict[int, str]:
    return dict(s.exec(select(Job.id, Job.status)).all())


class JobActions:
    def __init__(self, rows: list[dict]):
        self.rows = rows
        self._undo: list[tuple[str, dict[int, tuple[str, str]], set[int], set[int]]] = []
        with db.session() as s:
            self._start = (_statuses(s), _queued(s))
        self.refresh()

    def refresh(self) -> None:
        """Re-read status and queue membership (also after an apply or `job show` outside the table)."""
        with db.session() as s:
            statuses, queued = _statuses(s), _queued(s)
        for r in self.rows:
            ids = _ids(r)
            r["status"] = statuses.get(r["id"], r["status"])
            r["applied"] = any(statuses.get(i) == "applied" for i in ids)
            r["queued"] = any(i in queued for i in ids)

    def _change(self, what: str, statuses: dict[int, str], *, enqueue: list[int] = (), dequeue: list[int] = ()) -> int:
        """Apply one undoable change. Returns how many jobs joined the queue."""
        with db.session() as s:
            before = _queued(s)
            marks = {}
            for job_id, status in statuses.items():
                job = s.get(Job, job_id)
                marks[job_id] = (job.status, status)
                job.status = status
                s.add(job)
            s.commit()
            if dequeue:
                queue.remove(s, list(dequeue))
            if enqueue:
                queue.add(s, [s.get(Job, i) for i in enqueue], config.load_config().queue_order)
            after = _queued(s)
        if marks or before != after:
            self._undo.append((what, marks, after - before, before - after))
        self.refresh()
        return len(after - before)

    # -- keys ----------------------------------------------------------------

    def toggle_queue(self, rows: list[dict]) -> str:
        """Queue the rows; if every one is queued already, take them out."""
        if all(r["queued"] for r in rows):
            self._change(f"removing {_jobs(len(rows))} from the queue", {}, dequeue=[i for r in rows for i in _ids(r)])
            return f"Removed {_jobs(len(rows))} from the queue."
        todo = [r for r in rows if not r["queued"] and not r["applied"] and r["status"] not in queue.INACTIVE]
        if not todo:
            return "Not queued: already applied to, ignored, or closed."
        n = self._change(f"queueing {_jobs(len(todo))}", {}, enqueue=[r["id"] for r in todo])
        if not n:
            return "Already queued (the same role in another city)."
        skipped = len(rows) - n
        return f"Queued {_jobs(n)}." + (f" Skipped {skipped} already queued, applied to, ignored or closed." if skipped else "")

    def save(self, rows: list[dict]) -> str:
        todo = [r for r in rows if not r["applied"] and r["status"] not in (*LOCKED, "saved")]
        if not todo:
            return "Nothing to save: already saved, applied to, or closed."
        self._change(f"saving {_jobs(len(todo))}", {r["id"]: "saved" for r in todo})
        return f"Saved {_jobs(len(todo))}."

    def ignore(self, rows: list[dict]) -> str:
        """Ignore every copy of the role, and take it out of the queue."""
        todo = [r for r in rows if not r["applied"] and r["status"] not in (*LOCKED, "ignored")]
        if not todo:
            return "Nothing to ignore: already ignored, applied to, or closed."
        ids = [i for r in todo for i in _ids(r)]
        with db.session() as s:
            current = dict(s.exec(select(Job.id, Job.status).where(col(Job.id).in_(ids))).all())
        marks = {i: "ignored" for i, status in current.items() if status not in (*LOCKED, "ignored")}
        self._change(f"ignoring {_jobs(len(todo))}", marks, dequeue=ids)
        return f"Ignored {_jobs(len(todo))}. u brings {'it' if len(todo) == 1 else 'them'} back."

    def undo(self) -> str:
        if not self._undo:
            return "Nothing to undo."
        what, marks, added, removed = self._undo.pop()
        with db.session() as s:
            for job_id, (old, new) in marks.items():
                job = s.get(Job, job_id)
                if job is not None and job.status == new:  # changed since (e.g. applied): leave it
                    job.status = old
                    s.add(job)
            s.commit()
            if added:
                queue.remove(s, list(added))
            back = [j for i in removed if (j := s.get(Job, i)) is not None]
            if back:
                queue.add(s, back, config.load_config().queue_order)
        self.refresh()
        return f"Undid {what}."

    def open(self, row: dict) -> str:
        with db.session() as s:
            url = s.get(Job, row["id"]).url
        webbrowser.open(url)
        return f"Opened {url}"

    # -- on the way out --------------------------------------------------------

    def summary(self) -> str:
        """Net effect since the table opened, e.g. "3 queued, 1 saved"; empty if nothing changed."""
        with db.session() as s:
            statuses, queued = _statuses(s), _queued(s)
        old, old_queue = self._start
        bits = [(len(queued - old_queue), "queued"), (len(old_queue - queued), "taken out of the queue")]
        for status in ("saved", "ignored", "applied"):
            bits.append((sum(1 for i, st in statuses.items() if st == status and old.get(i) != status), status))
        return ", ".join(f"{n} {what}" for n, what in bits if n)
