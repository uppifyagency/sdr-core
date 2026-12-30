"""Local rehearsal commands. No command accepts a receipt, sync time, or transport override."""

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from sdr_core.adapters.mail.base import MailError
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt

from . import demo
from .binding import MailBinding
from .cycle import Delivery, configure, uid
from .mail import Receipts
from .report import ReportMode

COMMANDS = {
    "demo": "run the fictional first contact with FakeMailbox",
    "configure": "bind a trusted profile to a local simulation",
    "ingest": "scan the simulated mailbox and record a complete sync",
    "prepare": "prepare a sequence step or reply from a local JSON payload",
    "reserve": "reserve and dispatch one ready draft to FakeMailbox",
    "outcome": "reconcile an existing attempt from local receipts",
    "close-from-copy": "close an uncertain send from its Sent copy after checking it",
    "cycle": "run one active lane with fake mail and a prepared draft",
    "release": "release one message from quarantine after reading it, with a reason",
    "close-set-aside": "close the review of a message set aside, after reading it",
}


def add_parsers(commands):
    for name, description in COMMANDS.items():
        parser = commands.add_parser(name, help=description, description=description)
        parser.add_argument("--data-dir", type=Path, required=True)
        parser.add_argument("--profile", type=Path, required=True)
        if name == "demo":
            parser.add_argument("--runtime", choices=("fake", "codex"), default="fake")
        if name == "cycle":
            parser.add_argument("--report", type=ReportMode, choices=list(ReportMode))
        if name == "prepare":
            parser.add_argument("--payload", required=True, help="JSON object")
            group = parser.add_mutually_exclusive_group()
            group.add_argument("--reply", action="store_true")
            group.add_argument("--referral", action="store_true")
        if name in ("reserve", "outcome", "close-from-copy"):
            parser.add_argument("--outreach-id", required=True)
        if name == "close-set-aside":
            parser.add_argument("--message-id", required=True)
            parser.add_argument("--evidence", required=True)
        if name == "release":
            parser.add_argument("--mailbox", required=True)
            parser.add_argument("--folder", required=True)
            parser.add_argument("--uid-validity", type=int, required=True)
            parser.add_argument("--uid", type=int, required=True)
            parser.add_argument("--reason", required=True)


def _run(args: argparse.Namespace):
    name = args.command
    rules = OperationsProfile.load(args.profile)
    directory = args.data_dir
    store = Store(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = directory / (".demo" if name == "demo" else ".fake-mail")
    if not marker.is_file():
        if name not in ("demo", "configure") or any(directory.iterdir()):
            raise ValueError("use a dedicated empty simulation directory")
        marker.touch(exist_ok=False)
        if name == "demo":
            (directory / "active").touch()
    if name == "configure":
        return configure(store, rules, datetime.now(UTC)).result
    if name == "demo":
        demo.seed(store, rules)

    def clock():
        return demo.NOW if name == "demo" else datetime.now(UTC)

    box = FakeMailbox(clock)
    delivery = Delivery(
        store,
        args.profile,
        MailBinding(rules.profile, box),
        clock,
        report_mode=getattr(args, "report", None),
    )
    if name == "outcome":
        return {"status": delivery.reconcile(args.outreach_id)}
    if name == "close-from-copy":
        return {"status": delivery.close_from_copy(args.outreach_id)}
    snap = delivery.checked()
    if name == "prepare":
        command = Command.parse_untrusted(
            {
                "commandId": uid(),
                "type": "prepare_reply"
                if args.reply
                else "prepare_referral"
                if args.referral
                else "prepare_step",
                "at": clock().isoformat(),
                "payload": json.loads(args.payload),
            }
        )
        return store.execute(snap.revision, command).result
    if name == "ingest":
        count = delivery.sync()
        held = Receipts(directory).quarantined()
        return {
            "ingested": count,
            "quarantined": len(held),
            # Where each held message is, for `release`. Never its text or sender.
            "held": [
                {"mailbox": m, "folder": f, "uidValidity": v, "uid": u, "reason": r}
                for m, f, v, u, r in held
            ],
        }
    if name == "close-set-aside":
        return delivery.close_set_aside(args.message_id, args.evidence)
    if name == "release":
        place = (args.mailbox, args.folder, args.uid_validity, args.uid)
        return {"released": delivery.release_hold(*place, args.reason)}
    if name == "reserve":
        return {"status": delivery.dispatch(args.outreach_id)}
    runtime = demo.offline()
    if name == "demo" and args.runtime == "codex":
        runtime = demo.DemoRuntime()
    outcome = delivery.cycle(runtime)
    if name == "cycle" or outcome.status in ("failed", "busy", "paused", "suspended"):
        return encode(outcome)
    sent = [r for r in store.read().crm.outbox.values() if r.receipt]
    if len(sent) != 1:
        raise ValueError("demo did not complete")
    return {
        "status": sent[0].status,
        "threadId": sent[0].thread_id,
        "sentCount": len(sent),
        "dispatched": len(box.sent),
    }


def run(args):
    try:
        result = _run(args)
        print(json.dumps(result))
        return int(result.get("status") == "failed")
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        RevisionConflict,
        StoreCorrupt,
        MailError,
        sqlite3.Error,
    ) as error:
        # Never echo profile, model, provider or submitted payload text.
        print(f"sdr {args.command}: {type(error).__name__} (simulation stopped)", file=sys.stderr)
        return 2
