"""An approval-gated, lease-based executor for one ticket action per request."""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager


@contextmanager
def transaction(path):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def validate(plan):
    if not isinstance(plan, dict) or set(plan) != {"title", "queue", "priority"}:
        raise ValueError("expected title, queue and priority only")
    title = plan["title"]
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > 120
        or not title.isprintable()
    ):
        raise ValueError("invalid title")
    if plan["queue"] not in ("billing", "technical", "general") or plan[
        "priority"
    ] not in ("normal", "high"):
        raise ValueError("unsupported queue or priority")
    return json.dumps(plan, sort_keys=True, ensure_ascii=False)


def event(db, job, kind, now):
    db.execute("INSERT INTO events(job,kind,at) VALUES (?,?,?)", (job, kind, now))


def lookup(db, job):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    if row is None:
        raise KeyError(job)
    return row


class Queue:
    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with transaction(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, plan TEXT NOT NULL, state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, budget INTEGER NOT NULL,
                    lease_until REAL, owner TEXT, receipt TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY, job TEXT, kind TEXT, at REAL)""")
            db.execute("CREATE INDEX IF NOT EXISTS by_job ON events(job,seq)")

    def submit(self, plan, budget=3):
        body = validate(plan)
        if type(budget) is not int or not 1 <= budget <= 10:
            raise ValueError("attempt budget must be 1..10")
        job = uuid.uuid4().hex
        with transaction(self.path) as db:
            db.execute(
                "INSERT INTO jobs(id,plan,state,budget) VALUES (?,?,'pending',?)",
                (job, body, budget),
            )
            event(db, job, "submitted", self.clock())
        return job

    def decide(self, job, approve):
        if type(approve) is not bool:
            raise ValueError("approval must be explicit")
        with transaction(self.path) as db:
            if lookup(db, job)["state"] != "pending":
                raise ValueError("request already decided")
            state = "ready" if approve else "rejected"
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
            event(db, job, "approved" if approve else state, self.clock())

    def claim(self, job, ttl=30):
        if type(ttl) is not int or ttl <= 0:
            raise ValueError("expected positive lease seconds")
        with transaction(self.path) as db:
            row = lookup(db, job)
            now = self.clock()
            expired = row["state"] == "running" and row["lease_until"] <= now
            if row["state"] != "ready" and not expired:
                return None
            if row["attempts"] >= row["budget"]:
                db.execute(
                    "UPDATE jobs SET state='review',owner=NULL,lease_until=NULL WHERE id=?",
                    (job,),
                )
                event(db, job, "budget_exhausted", now)
                return None
            owner = uuid.uuid4().hex
            db.execute(
                """UPDATE jobs SET state='running',attempts=attempts+1,
                       owner=?,lease_until=? WHERE id=?""",
                (owner, now + ttl, job),
            )
            event(db, job, "reclaimed" if expired else "claimed", now)
            return owner, json.loads(row["plan"])

    def finish(self, job, owner, receipt):
        if not isinstance(receipt, str) or not receipt.strip():
            raise ValueError("receipt required")
        with transaction(self.path) as db:
            now = self.clock()
            updated = db.execute(
                """UPDATE jobs SET state='done',receipt=?,owner=NULL,lease_until=NULL
                        WHERE id=? AND state='running' AND owner=? AND lease_until>?""",
                (receipt, job, owner, now),
            )
            if updated.rowcount != 1:
                return False
            event(db, job, "completed", now)
            return True

    def work(self, job, tool, ttl=30):
        claim = self.claim(job, ttl)
        if claim is None:
            return False
        owner, plan = claim
        # Never keep the job transaction open during a slow tool invocation.
        # If the call fails or this process dies, recovery uses the SAME job key.
        receipt = tool(job, plan)
        return self.finish(job, owner, receipt)

    def reconcile(self, job, desk):
        """Read back a previously committed ticket without submitting a new write."""
        row = self.inspect(job)
        if row["state"] not in ("review", "running"):
            return False
        receipt = desk.find(job, row["plan"])
        if receipt is None:
            return False  # Absence is not proof of failure for an in-flight call.
        with transaction(self.path) as db:
            now = self.clock()
            updated = db.execute(
                """UPDATE jobs SET state='done',receipt=?,owner=NULL,lease_until=NULL
                   WHERE id=? AND attempts=? AND
                   (state='review' OR (state='running' AND lease_until<=?))""",
                (receipt, job, row["attempts"], now),
            )
            if updated.rowcount != 1:
                return False
            event(db, job, "reconciled", now)
            return True

    def inspect(self, job):
        with transaction(self.path) as db:
            row = dict(lookup(db, job))
            row.pop("owner")
            row["plan"] = json.loads(row["plan"])
            row["events"] = [
                dict(e)
                for e in db.execute(
                    "SELECT kind,at FROM events WHERE job=? ORDER BY seq", (job,)
                )
            ]
            return row


class TicketDesk:
    """A separate database models a provider with durable idempotency keys."""

    def __init__(self, path):
        self.path = path
        with transaction(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tickets (
                ticket INTEGER PRIMARY KEY, operation TEXT NOT NULL UNIQUE, body TEXT NOT NULL)""")

    def __call__(self, key, plan):
        body = validate(plan)
        with transaction(self.path) as db:
            db.execute(
                "INSERT INTO tickets(operation,body) VALUES (?,?) ON CONFLICT(operation) DO NOTHING",
                (key, body),
            )
            row = db.execute(
                "SELECT * FROM tickets WHERE operation=?", (key,)
            ).fetchone()
            if row["body"] != body:
                raise ValueError("operation key reused with a different plan")
            return f"T-{row['ticket']:04d}"

    def find(self, key, plan):
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM tickets WHERE operation=?", (key,)
            ).fetchone()
            if row is None:
                return None
            if row["body"] != validate(plan):
                raise ValueError("stored ticket does not match the approved plan")
            return f"T-{row['ticket']:04d}"

    def count(self):
        with transaction(self.path) as db:
            return db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
