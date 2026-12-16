"""Research bridge to the public Ghost Map 2 Chrome extension."""

import hashlib
import json
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen

from sdr_core.adapters.prospect_source import Candidate, SourceRequest
from sdr_core.adapters.prospect_source.checkpoint import stage_partial
from sdr_core.core.candidates import site_host
from sdr_core.core.codec import decode
from sdr_core.core.model import ContactStatus, EmailAddress, SourceKey
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt, WriterBusy

RELEASE = "https://github.com/uppifyagency/ghost-map-2/releases/download/v0.2.0/"
ZIP = "ghost-map-2-v0.2.0.zip"
SHA256 = "a5dfdc279b614664457019d0ea20ede49d065487349ab2331af11fdd265a08e5"


def download(path: Path):
    context = ssl.create_default_context()
    if (
        sys.platform == "darwin"
        and not context.get_ca_certs()
        and Path("/etc/ssl/cert.pem").is_file()
    ):
        context.load_verify_locations("/etc/ssl/cert.pem")
    with urlopen(RELEASE + ZIP, timeout=30, context=context) as response:
        data = response.read(32 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("unexpected extension checksum")
    with path.open("xb") as target:
        target.write(data)


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate export field")
    return result


def _place(place: dict) -> Candidate:
    key = place["key"]
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing place key")
    name, website, city, country = (place[k] for k in ("title", "website", "city", "countryCode"))
    if any(v is not None and not isinstance(v, str) for v in (name, website, city, country)):
        raise ValueError("invalid place fields")
    status = ContactStatus(place["emailStatus"])
    if status == ContactStatus.BLOCKED:
        raise ValueError("provider block in export")
    emails, contacts, pec = (place[k] for k in ("emails", "emailContacts", "pec"))
    if not all(isinstance(v, list) for v in (emails, contacts, pec)):
        raise ValueError("expected contact lists")
    if not all(isinstance(v, str) for v in emails + pec):
        raise ValueError("invalid address list")
    host = site_host(website)
    verified = []
    if host and status == ContactStatus.FOUND:
        for contact in contacts:
            address = contact["address"]
            source = contact["sourceUrl"]
            if (
                contact["kind"] == "generic"
                and address in emails
                and address not in pec
                and isinstance(source, str)
                and site_host(source) == host
            ):
                verified.append(EmailAddress(address))
    return Candidate(
        SourceKey("gm2-" + hashlib.sha256(key.encode()).hexdigest()),
        name,
        website,
        city,
        country,
        tuple(dict.fromkeys(verified)),
        status,
    )


def read_export(path: Path) -> tuple[Candidate, ...]:
    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    places = data["places"]
    if (
        not isinstance(places, list)
        or not places
        or type(data["count"]) is not int
        or data["count"] != len(places)
    ):
        raise ValueError("expected a nonempty Ghost Map 2 places JSON with matching count")
    rows = tuple(_place(p) for p in places)
    if len({r.key for r in rows}) != len(rows):
        raise ValueError("duplicate place")
    return rows


def add_parser(commands):
    parser = commands.add_parser("ghost", help="Ghost Map 2 · discover companies and check sites")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--setup", action="store_true", help="install and test the research worker")
    action.add_argument(
        "--check", action="store_true", help="exercise the installed extension offline"
    )
    parser.add_argument(
        "--areas", type=Path, help="enable scheduled searches for these areas during setup"
    )
    action.add_argument("--download", type=Path, metavar="NEW_ZIP")
    action.add_argument("--inspect", type=Path, metavar="PLACES_JSON")
    action.add_argument("--stage", type=Path, metavar="PLACES_JSON")
    parser.add_argument("--request", type=Path, help="SourceRequest JSON for partial review")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--region-reason")
    parser.set_defaults(ghost_parser=parser)


def run(args):
    parser = args.ghost_parser
    try:
        if args.stage and not (args.data_dir and args.request):
            parser.error("--stage requires --data-dir and --request")
        if args.areas and not args.setup:
            parser.error("--areas needs --setup")
        if args.setup or args.check:
            from sdr_core.ghost_browser import areas, check

            if not args.data_dir:
                parser.error("--setup and --check require --data-dir")
            directory = args.data_dir
            if args.setup:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not (directory / ZIP).exists():
                    download(directory / ZIP)
            check(directory)
            if args.areas:
                from sdr_core.core.candidates import policy_for
                from sdr_core.core.codec import encode

                rules = Store(directory).read().crm.operations
                if not rules or any((directory / f).exists() for f in (".demo", ".fake-mail")):
                    raise ValueError("use a configured delivery store outside simulations")
                plans = areas(args.areas)
                if not plans:
                    raise ValueError("provide at least one search area")
                for plan in plans:
                    plan.request(datetime.now(UTC).date())
                    policy = policy_for(rules.profile, rules.registry, plan.market, plan.segment)
                    market = next(m for m in rules.profile.markets if m.name == plan.market)
                    if (
                        plan.region not in market.regions
                        or plan.country.upper() not in policy.countries
                    ):
                        raise ValueError("area outside profile")
                with (directory / "ghost-map.json").open("x", encoding="utf-8") as file:
                    json.dump(encode(plans), file)
                print("Search areas enabled for active research cycles.")
            print("Ghost Map 2 ready · verified ZIP, Chromium worker and JSON export")
        elif args.download:
            download(args.download)
            print("SHA-256 verified. Unzip, then Load unpacked at chrome://extensions.")
        elif args.inspect or args.stage:
            try:
                rows = read_export(args.inspect or args.stage)
            except (KeyError, TypeError, ValueError, RecursionError):
                # Do not echo contact data from an untrusted export to the terminal.
                raise ValueError("invalid, duplicate or blocked Ghost Map 2 places data") from None
            report = {"places": len(rows), "withGenericContact": sum(bool(r.emails) for r in rows)}
            if args.stage:
                request = decode(
                    SourceRequest,
                    json.loads(args.request.read_text(encoding="utf-8"), object_pairs_hook=_unique),
                )
                stage_partial(
                    Store(args.data_dir),
                    request,
                    rows,
                    datetime.now(UTC),
                    region_reason=args.region_reason,
                )
                report.update(requestId=request.id, coverage="partial")
            print(json.dumps(report))
        else:
            print("👻 Ghost Map 2 · https://github.com/uppifyagency/ghost-map-2")
            parser.print_help()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        RevisionConflict,
        StoreCorrupt,
        WriterBusy,
    ) as exc:
        print(f"sdr ghost: {exc}", file=sys.stderr)
        return 2
    return 0
