"""One isolated public Ghost Map 2 worker per research request."""

import hashlib
import io
import json
import tempfile
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from sdr_core.adapters.prospect_source import SourceRequest, SourceState, SourceStatus, checkpoint
from sdr_core.core.candidates import Screen, policy_for, screen
from sdr_core.core.codec import decode
from sdr_core.core.model import ContactStatus, SegmentId
from sdr_core.ghost import SHA256, ZIP, _place, _unique


@dataclass(frozen=True)
class Area:
    market: str
    region: str
    segment: SegmentId
    query: str
    language: str
    country: str
    lat: float
    lon: float
    radius_km: float
    attempt: int = 1

    def request(self, day):
        if not (-85 <= self.lat <= 85 and -180 <= self.lon <= 180 and 0 < self.radius_km <= 200):
            raise ValueError("invalid Ghost Map area")
        return SourceRequest(
            day, self.market, self.region, self.segment, self.query, self.language, self.attempt
        )


def areas(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    if isinstance(data, dict):
        if data.get("enabled") is False:
            return ()
        if data.get("enabled") is True:
            data = data.get("areas")
    return decode(tuple[Area, ...], data)


@contextmanager
def browser(directory: Path):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ValueError("install sdr-core[ghost] and run playwright install chromium") from None
    data = (directory / ZIP).read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("unexpected extension checksum")
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        extension = Path(tmp) / "extension"
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(extension)
        # Import the release's exported core in the worker's own module scope.
        (extension / "bridge.js").write_text(
            'import {core} from "./sw.js"; globalThis.sdrCore = core;', encoding="utf-8"
        )
        manifest = extension / "manifest.json"
        config = json.loads(manifest.read_text())
        config["background"]["service_worker"] = "bridge.js"
        manifest.write_text(json.dumps(config), encoding="utf-8")
        try:
            context = pw.chromium.launch_persistent_context(
                str(Path(tmp) / "profile"),
                channel="chromium",
                headless=True,
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
            )
            try:
                worker = next(iter(context.service_workers), None) or context.wait_for_event(
                    "serviceworker", timeout=15000
                )
                worker.evaluate("async () => {await globalThis.sdrCore()}")
                yield worker
            finally:
                context.close()
        except Error as exc:
            raise ValueError("Ghost Map worker unavailable, check Chromium installation") from exc


def command(worker, kind, **args):
    reply = worker.evaluate(
        "async c => (await sdrCore()).commands.handle(c)", {"type": kind, **args}
    )
    if not reply["ok"]:
        raise ValueError(f"Ghost Map rejected {kind}")
    return reply["value"]


def check(directory):
    with browser(directory) as worker:
        command(worker, "import-websites", fileName="example.txt", hosts=["example.test"])
        result = command(worker, "export", format="places-json")
        rows = json.loads(result["text"])["places"]
        if len(rows) != 1 or not _place(rows[0]).website:
            raise ValueError("Ghost Map self-test failed")


def wait(worker, run_id, guard):
    while True:
        guard()
        state = command(worker, "snapshot")
        view = next((v for v in state["runs"] if v["run"]["id"] == run_id), None)
        if (
            not view
            or view["run"]["status"] not in ("running", "done")
            or any(
                view["outcomes"].get(reason) for reason in ("captcha", "consent", "rate_limited")
            )
        ):
            raise ValueError("Ghost Map stopped or blocked")
        if view["run"]["status"] == "done":
            return view
        time.sleep(1)


def collect(directory, area, guard, select):
    with browser(directory) as worker:
        settings = command(worker, "snapshot")["settings"]
        settings["maps"].update(country=area.country.lower(), language=area.language)
        command(worker, "save-settings", settings=settings)
        guard()
        config = dict(
            kind="area",
            label=area.region,
            shape=dict(
                kind="circle", center=dict(lat=area.lat, lon=area.lon), radiusKm=area.radius_km
            ),
            spacingKm=5,
            keywords=[area.query],
        )
        run_id = command(worker, "start-run", config=config)["runId"]
        view = wait(worker, run_id, guard)
        result = worker.evaluate("async id => (await sdrCore()).ledger.areaResults(id)", run_id)
        if result["status"] != "done" or view["missingCells"]:
            raise ValueError("incomplete area")
        keys = {item["place"]["key"] for item in result["places"]}

        def export():
            data = json.loads(command(worker, "export", format="places-json")["text"])
            rows = {p["key"]: _place(p) for p in data["places"] if p["key"] in keys}
            if rows.keys() != keys:
                raise ValueError("area identities changed")
            return rows

        rows = export()
        selected = select(rows)
        partial = False
        if selected:
            guard()
            site_id = worker.evaluate(
                """async keys => {
                const core = await sdrCore();
                const id = await core.ledger.createRun({kind:'email',scope:'pending'},Date.now(),
                    ({places}) => places.filter(p=>keys.includes(p.key)).map(p=>({
                        kind:'site-email',placeKey:p.key,website:p.website})));
                void core.engine.tick();
                return id;
            }""",
                selected,
            )
            jobs = wait(worker, site_id, guard)["jobs"]["site-email"]
            if jobs["pending"] or jobs["leased"] or jobs["done"] + jobs["failed"] != len(selected):
                raise ValueError("inconsistent site counts")
            partial = bool(jobs["failed"])
            if not jobs["done"]:
                raise ValueError("no finished site checks")
            outcomes = worker.evaluate(
                """async id => (await (await sdrCore()).ledger.snapshotRows(1))
                .jobs.filter(j=>j.runId===id).map(j=>[j.input.placeKey,j.state.tag])""",
                site_id,
            )
            states = dict(outcomes)
            if (
                len(outcomes) != len(selected)
                or set(states) != set(selected)
                or list(states.values()).count("done") != jobs["done"]
                or list(states.values()).count("failed") != jobs["failed"]
            ):
                raise ValueError("site results differ from selection")
            rows = export()
            for key, status in states.items():
                if status == "failed":
                    rows[key] = replace(rows[key], emails=(), contact_status=ContactStatus.ERROR)
        return tuple(rows.values()), partial


def search(store, queue, current, *, market=None):
    directory = store.directory
    path = directory / "ghost-map.json"
    if not path.is_file() or any((directory / name).exists() for name in (".demo", ".fake-mail")):
        return False
    day = date.fromisoformat(queue.details["date"])
    slots = {(b["market"], b["nextRegion"], b["segment"]) for b in queue.details["prospectingDue"]}
    for area in areas(path):
        if market is not None and area.market != market:
            continue
        if (area.market, area.region, area.segment) not in slots:
            continue
        request = area.request(day)
        snap, _, _ = current()
        rules = snap.crm.operations
        policy = policy_for(rules.profile, rules.registry, area.market, area.segment)
        if area.country.upper() not in policy.countries:
            raise ValueError("country outside market")
        marker = directory / f"ghost-{request.id}.json"
        if marker.exists():
            continue

        def guard(snap=snap, area=area):
            live, now, _ = current()
            if live.revision != snap.revision or not path.is_file() or area not in areas(path):
                raise ValueError("research context changed")
            return now

        def select(rows, snap=snap, policy=policy):
            reasons = screen(tuple(rows.values()), snap.crm, policy)
            return [k for k, c in rows.items() if reasons[c.key] == Screen.VERIFY_CONTACT]

        guard()
        with marker.open("x", encoding="utf-8") as file:
            json.dump({"state": "hold", "requestId": request.id}, file)
        rows, partial = collect(directory, area, guard, select)
        now = guard()
        if partial:
            checkpoint.stage_partial(store, request, rows, now)
        else:
            checkpoint.stage(store, request, SourceState(SourceStatus.DONE, candidates=rows), now)
        marker.write_text(
            json.dumps({"state": "review", "requestId": request.id}), encoding="utf-8"
        )
        return True
    return False
