"""A command-line ticket agent. Approval and execution are separate operations."""

import argparse
import json
import tempfile
from pathlib import Path

from planner import local, propose
from workflow import Queue, TicketDesk


def demo():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        now = [100]
        queue = Queue(path / "queue.sqlite", lambda: now[0])
        desk = TicketDesk(path / "tickets.sqlite")
        job = queue.submit(local("紧急：登录故障"))
        queue.decide(job, True)

        def lose_reply(key, plan):
            desk(key, plan)
            raise TimeoutError("the ticket was created but the reply was lost")

        try:
            queue.work(job, lose_reply)
        except TimeoutError:
            pass
        before = queue.inspect(job)["state"]
        now[0] += 31
        restarted = Queue(path / "queue.sqlite", lambda: now[0])
        restarted.work(job, desk)
        row = restarted.inspect(job)
        return dict(
            after_timeout=before,
            final=row["state"],
            attempts=row["attempts"],
            tickets=desk.count(),
            receipt=row["receipt"],
            events=row["events"],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("state"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo")
    submit = sub.add_parser("submit")
    submit.add_argument("text")
    submit.add_argument("--model", action="store_true")
    for cmd in ("show", "approve", "reject", "work", "reconcile"):
        sub.add_parser(cmd).add_argument("id")
    args = parser.parse_args()
    if args.command == "demo":
        result = demo()
    else:
        args.dir.mkdir(parents=True, exist_ok=True)
        queue = Queue(args.dir / "queue.sqlite")
        if args.command == "submit":
            plan = propose(args.text) if args.model else local(args.text)
            args.id = queue.submit(plan)
        elif args.command in ("approve", "reject"):
            queue.decide(args.id, args.command == "approve")
        elif args.command == "reconcile":
            queue.reconcile(args.id, TicketDesk(args.dir / "tickets.sqlite"))
        elif args.command == "work":
            queue.work(args.id, TicketDesk(args.dir / "tickets.sqlite"))
        result = queue.inspect(args.id)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
