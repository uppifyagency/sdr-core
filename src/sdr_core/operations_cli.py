"""Local readouts and a fixed set of work commands. No provider or configuration writes."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt
from sdr_core.lanes.queue import Lane, lane_queue

WRITES = {
    "close-sequence": "close_sequence",
    "set-second-contact": "set_second_contact",
    "skip-follow-up": "skip_follow_up",
    "experiment": "declare_experiment",
    "park": "park",
    "park-batch": "park_batch",
    "update-deal": "update_deal",
    "resolve-non-commercial": "resolve_non_commercial",
    "confirm-reply": "confirm_reply",
    "apply-note": "apply_note",
    "record-report": "record_report",
    "close-contact-check": "close_contact_check",
}
COMMANDS = {
    "close-sequence": "end an active sequence with prospectId, email and reason",
    "set-second-contact": "record a public alternate address and source, or clear it",
    "skip-follow-up": "defer a due step until tomorrow with prospectId, email and reason",
    "queue": "list work for one CRM snapshot",
    "report": "show today's private report without sending it",
    "metrics": "export anonymous aggregate metrics",
    "experiment": "declare an experiment with id, dimension and variants",
    "park": "defer a prospect with prospectId, reason and optional until and requalify",
    "park-batch": "defer prospects atomically with a parks array",
    "update-deal": "record a prospectId and deal transition",
    "resolve-non-commercial": "dismiss unrelated or automatic mail with messageId and evidence",
    "confirm-reply": "mark a message under review as a reply with messageId and evidence",
    "apply-note": "record what an owner note says and what the CRM may change because of it",
    "record-report": "acknowledge a delivered report with a receipt",
    "close-contact-check": "close a contact check with checkId and outcome",
    "contact-checks": "list the contact addresses an operator must still verify",
    "read-message": "show one customer message and our last send to the same person",
}


def add_parsers(commands: argparse._SubParsersAction) -> None:
    for name, description in COMMANDS.items():
        parser = commands.add_parser(name, help=description, description=description)
        parser.add_argument("--data-dir", type=Path, default=Path.home() / ".sdr")
        if name != "metrics":
            parser.add_argument("--profile", type=Path, help="default: DATA_DIR/profile")
        if name == "queue":
            parser.add_argument("--lane", type=Lane, choices=list(Lane))
        if name == "read-message":
            parser.add_argument("--message-id", required=True, help="id or replyTo of a queue row")
        if name in WRITES:
            parser.add_argument("--command-id", required=True)
            parser.add_argument("--payload", required=True, help="JSON object")


def run(args: argparse.Namespace) -> int:
    try:
        store = Store(args.data_dir)
        snapshot = store.read()
        crm = snapshot.crm
        now = datetime.now(UTC)
        if args.command == "metrics":
            from sdr_core.core.report import anonymous_metrics

            result = anonymous_metrics(crm, now)
        else:
            rules = OperationsProfile.load(args.profile or args.data_dir / "profile")
            if crm.operations is not None and crm.operations != rules:
                raise ValueError("profile differs from the configured CRM")
            if args.command == "queue":
                from sdr_core.core.queue import build_queue

                result = build_queue(crm, rules, now).as_json()
                if args.lane:
                    result = lane_queue(result, args.lane)
                    if args.lane == Lane.OUTREACH:
                        from sdr_core.delivery.evidence import follow_evidence

                        result["followUps"] = [
                            row | {"evidence": proof}
                            if (proof := follow_evidence(snapshot, row))
                            else row
                            for row in result["followUps"]
                        ]
            elif args.command == "contact-checks":
                from sdr_core.core.prospecting import pending_contact_checks

                result = encode(pending_contact_checks(crm))
            elif args.command == "read-message":
                from sdr_core.core.conversation import read_message

                result = read_message(snapshot, args.message_id)
            elif args.command == "report":
                from sdr_core.core.report import report

                result = report(crm, rules.profile, now)
            else:
                if not crm.operations:
                    raise ValueError("operations profile required")
                command = Command.parse_untrusted(
                    {
                        "commandId": args.command_id,
                        "type": WRITES[args.command],
                        "at": now.isoformat(),
                        "payload": json.loads(args.payload),
                    }
                )
                result = encode(store.execute(snapshot.revision, command))
        print(json.dumps(result, allow_nan=False))
        return 0
    except (OSError, ValueError, StoreCorrupt, RevisionConflict) as error:
        detail = "cannot export metrics" if args.command == "metrics" else str(error)
        print(f"sdr {args.command}: {detail}", file=sys.stderr)
        return 2
