"""The `workbudget cloud` command."""

import argparse
import sys
import time
from contextlib import closing
from pathlib import Path

from . import settings
from .batch import Order
from .ledger import Ledger, OverCap, dollars
from .machines import CLASSES, UnknownMachine, candidates
from .packing import PackingError, gather
from .sender import LOG, OVERRUN_MINUTES, AlreadyFollowed, Sender, UnknownBatch
from .service import HuggingFace, ServiceError

IMAGE = "ghcr.io/astral-sh/uv:python3.12-bookworm"
# The same code `workbudget run` uses for a command that was not started.
NOT_SENT = 75
LOG_TAIL = 15


def parser():
    cli = argparse.ArgumentParser(
        prog="workbudget cloud",
        description="Run scripts on rented machines, within a monthly spending cap.",
    )
    actions = cli.add_subparsers(dest="action", required=True)
    run = actions.add_parser(
        "run", usage="%(prog)s OWNER [options] -- COMMAND ...",
        help="send a command, wait for it, and bring its results back",
        description="The command runs on Linux in a folder holding the files sent. It should "
        "write what you want back to $RESULTS.",
    )
    run.add_argument("owner", help="your branch or session")
    run.add_argument("--machine", default="cpu",
                     help=f"{', '.join(CLASSES)}, or a name from `prices` (default: cpu)")
    run.add_argument("--minutes", type=minutes, default=20,
                     help="stop each job after this long, setup included (default: 20)")
    run.add_argument("--send", nargs="+", default=[], metavar="PATH",
                     help="files and folders the command needs")
    run.add_argument("--each", nargs="+", default=[], metavar="VALUE",
                     help="run once per value, all at the same time on their own machines. "
                     "{each} in the command becomes the value")
    run.add_argument("--results", default="cloud-results", metavar="FOLDER",
                     help="where results go (default: cloud-results)")
    run.add_argument("--image", default=IMAGE,
                     help="container image (default: Python 3.12 with uv)")
    fetch = actions.add_parser("fetch", help="pick a batch up again after its sender was closed")
    fetch.add_argument("batch")
    stop = actions.add_parser("stop", help="stop a batch's machines, keeping results so far")
    stop.add_argument("batch")
    actions.add_parser("status", help="show spending this month and what is running")
    actions.add_parser("prices", help="list machines and what they cost")
    return cli


def minutes(text):
    number = int(text)
    if not 1 <= number <= 1440:
        raise argparse.ArgumentTypeError("must be between 1 and 1440")
    return number


def split_command(words):
    """Everything after the first -- belongs to the command, whatever it looks like."""
    if "--" not in words:
        return words, ()
    place = words.index("--")
    return words[:place], tuple(words[place + 1:])


def main(words, home=settings.HOME, connect=HuggingFace, now=time.time):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    words, command = split_command(words)
    cli = parser()
    args = cli.parse_args(words)
    if args.action == "run" and not command:
        cli.error("run needs -- and then the command to send")
    args.command = command
    try:
        cap = settings.read_cap(home)
        with closing(Ledger(Path(home) / "ledger.db", cap, now)) as ledger:
            return ACTIONS[args.action](Sender(ledger, connect(), say), args)
    except OverCap as refusal:
        say(f"Not sent: {refusal}. Only the owner may raise the cap. Ask for fewer minutes, "
            "fewer jobs or a cheaper machine.")
        return NOT_SENT
    except (PackingError, UnknownMachine, UnknownBatch, AlreadyFollowed, ServiceError,
            settings.SettingsError) as error:
        say(f"workbudget cloud: {error}")
        return 2


def say(text):
    print(text, flush=True)


def run(sender, args):
    order = Order(
        owner=args.owner, command=args.command, values=tuple(args.each),
        machines=tuple(candidates(args.machine, sender.prices)), image=args.image,
        minutes=args.minutes, results=str(Path(args.results).resolve()),
    )
    parcel = gather(args.send, Path.cwd())
    for name in parcel.left_out:
        say(f"left out, because it may hold secrets: {name}")
    batch = sender.send(order, parcel)
    jobs = "1 job" if order.parts == 1 else f"{order.parts} jobs"
    say(f"{batch}: {jobs} on {' or '.join(order.machines)}, {size_text(parcel)} sent. "
        f"{budget_text(sender)}")
    return watch(sender.follow, batch, sender)


def size_text(parcel):
    return f"{len(parcel.files)} files ({parcel.size / 1024**2:.1f} MB)"


def budget_text(sender):
    totals = sender.ledger.totals()
    return (
        f"This month: {dollars(totals.paid + totals.outside)} spent, {dollars(totals.held)} held "
        f"for running jobs, {dollars(totals.left)} left of {dollars(totals.cap)}"
    )


def watch(follow, batch, sender):
    try:
        ended = follow(batch)
    except KeyboardInterrupt:
        say(f"Its machines keep running. `workbudget cloud fetch {batch}` brings the results "
            f"back, and `workbudget cloud stop {batch}` stops them.")
        return 130
    for part in ended:
        say(f"{part.name}: {part.outcome}, {dollars(part.cost)}, {part.files} result files in "
            f"{part.folder}")
        if not part.succeeded:
            show_log_tail(part)
    say(budget_text(sender))
    return 0 if all(part.succeeded for part in ended) else 1


def show_log_tail(part):
    log = part.folder / LOG
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines()[-LOG_TAIL:]:
            say(f"    {line}")


def fetch(sender, args):
    row = sender.ledger.batch(args.batch)
    if row is not None and row["done"]:
        folder = Path(sender.order(args.batch).results) / args.batch
        say(f"{args.batch} has ended, and its results were put in {folder}")
        return 0
    return watch(sender.take_over, args.batch, sender)


def stop(sender, args):
    say(f"Stopping {args.batch}: {sender.stop(args.batch)} machines")
    try:
        sender.follow(args.batch)
    except AlreadyFollowed:
        say("The process that sent it will bring back what there is.")
    say(budget_text(sender))
    return 0


def status(sender, args):
    active = sender.reconcile()
    say(budget_text(sender))
    for row in sender.ledger.open_batches():
        jobs = sender.ledger.jobs_of(row["batch"])
        waiting = sum(job["paid"] is None for job in jobs)
        state = f"{waiting} of {len(jobs)} jobs not ended" if waiting else "ended, not fetched"
        say(f"{row['batch']} ({row['owner']}): {state}")
    elsewhere = [job for job in active if job.token is None]
    if elsewhere:
        say(f"Started without this command: {len(elsewhere)} running "
            f"({', '.join(sorted({job.machine for job in elsewhere}))})")
    return 0


def prices(sender, args):
    sender.reconcile()
    left = sender.ledger.totals().left
    grouped = {machine for names in CLASSES.values() for machine in names}
    for name, machines in CLASSES.items():
        for machine in machines:
            if machine in sender.prices:
                say(price_line(name, machine, sender.prices[machine], left))
    for machine, offer in sorted(sender.prices.items(), key=lambda item: item[1].rate):
        if machine not in grouped:
            say(price_line("", machine, offer, left))
    return 0


def price_line(group, machine, offer, left):
    affordable = max(0, left // offer.rate - OVERRUN_MINUTES)
    note = "" if offer.available else ", none free now"
    return (f"{group:6} {machine:16} ${offer.rate * 60 / 1e6:5.2f}/hour  {offer.description}"
            f"{note}; {affordable} minutes left under the cap")


ACTIONS = {"run": run, "fetch": fetch, "stop": stop, "status": status, "prices": prices}
