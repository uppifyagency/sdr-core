import hashlib
import io
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_delivery_cycle import EXAMPLE, setup, start
from test_prospect_source import admit, candidate, request
from test_research_batches import NOW, answer

from sdr_core import ghost
from sdr_core.adapters.prospect_source import checkpoint
from sdr_core.cli import main
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, rebuild
from sdr_core.core.model import CommandRejected
from sdr_core.delivery import demo
from sdr_core.delivery.evidence import follow_evidence

pytest_plugins = ["test_research_batches"]


def place(i=1, **changes):
    row = candidate(i)
    return (
        dict(
            key=f"maps:{i}",
            title=row.name,
            website=row.website,
            city=row.city,
            countryCode=row.country,
            emails=list(row.emails),
            pec=[],
            emailStatus="found",
            emailContacts=[
                dict(kind="generic", address=row.emails[0], sourceUrl=row.website + "/contact")
            ],
        )
        | changes
    )


def export(tmp_path, *rows):
    path = tmp_path / "places.json"
    path.write_text(json.dumps(dict(count=len(rows), places=rows)))
    return path


def test_partial_review(host, tmp_path, monkeypatch, capsys):
    path = export(tmp_path, place(), place(2, emailStatus="error"))
    assert main(["ghost", "--inspect", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"places": 2, "withGenericContact": 1}
    assert not (tmp_path / "source-reviews").exists()
    req = tmp_path / "request.json"
    req.write_text(json.dumps(encode(request())))

    class Clock:
        @staticmethod
        def now(tz):
            return NOW.astimezone(tz)

    monkeypatch.setattr(ghost, "datetime", Clock)
    args = ["ghost", "--stage", str(path), "--request", str(req), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    snap = host.store.read()
    (item,) = checkpoint.pending(host.store, snap, NOW)
    (row,) = item.remaining(snap)
    assert row.emails == candidate(1).emails and not snap.crm.prospects
    assert host.cycle(answer({row.key: admit(1)})).status == "completed"
    done = host.store.read()
    assert len(done.crm.prospects) == len(done.crm.contact_checks) == 1
    assert not next(iter(done.crm.contact_checks.values())).emails
    assert not done.crm.prospecting and item.lot.close_id in done.ledger
    assert rebuild(done.ledger.values()) == done.crm
    assert main(args) == 2
    assert not checkpoint.pending(host.store, done, NOW)
    with pytest.raises(CommandRejected):
        Command.parse_untrusted({"type": "recover_source_lot"})


@pytest.mark.parametrize(
    "changes",
    [
        dict(emailContacts=[]),
        dict(pec=list(candidate(1).emails)),
        dict(emailStatus="no_email"),
        dict(
            emailContacts=[
                dict(
                    kind="generic",
                    address=candidate(1).emails[0],
                    sourceUrl="https://elsewhere.example",
                )
            ]
        ),
    ],
)
def test_unproven_addresses_removed(tmp_path, changes):
    assert not ghost.read_export(export(tmp_path, place(**changes)))[0].emails


def test_invalid_exports(tmp_path):
    for rows in [[], [place(), place()], [place(emailStatus="blocked")]]:
        assert main(["ghost", "--inspect", str(export(tmp_path, *rows))]) == 2
    path = export(tmp_path, place())
    path.write_text('{"count":1,"count":0,"places":[]}')
    assert main(["ghost", "--inspect", str(path)]) == 2


def test_download(tmp_path, monkeypatch):
    path = tmp_path / "extension.zip"
    monkeypatch.setattr(ghost, "urlopen", lambda *a, **kw: io.BytesIO(b"zip"))
    args = ["ghost", "--download", str(path)]
    assert main(args) == 2 and not path.exists()
    monkeypatch.setattr(ghost, "SHA256", hashlib.sha256(b"zip").hexdigest())
    assert main(args) == 0 and path.read_bytes() == b"zip"
    assert main(args) == 2


def test_followup_proof(tmp_path, monkeypatch, capsys):
    start(tmp_path)
    service, box = setup(tmp_path)
    runtime = demo.offline()
    service.cycle(runtime)
    assert "firstSend" not in runtime.calls[0][0]
    snap = service.store.read()
    (first,) = snap.crm.outbox.values()
    row = dict(step=2, prospectId=first.prospect_id, email=first.to, threadId=first.thread_id)
    assert follow_evidence(snap, row) is None
    service.sync()
    snap = service.store.read()
    proof = follow_evidence(snap, row)
    assert proof["firstSend"]["body"] == box.sent[0].body
    assert proof["dossier"]["research"]
    assert follow_evidence(snap, row | {"threadId": "other"}) is None
    assert follow_evidence(replace(snap, ledger={}), row) is None
    bad = replace(first, body="changed")
    assert (
        follow_evidence(replace(snap, crm=replace(snap.crm, outbox={first.id: bad})), row) is None
    )
    service.clock = lambda: demo.NOW + timedelta(days=4)
    service.sync()

    class Due:
        @staticmethod
        def now(tz):
            return service.clock().astimezone(tz)

    monkeypatch.setattr("sdr_core.operations_cli.datetime", Due)
    args = ["queue", "--profile", str(EXAMPLE), "--data-dir", str(tmp_path)]
    for lane in ["replies", "research", "outreach", None]:
        assert main(args + (["--lane", lane] if lane else [])) == 0
        data = capsys.readouterr().out
        assert ("firstSend" in data) == (lane == "outreach")

    runtime = demo.offline()
    service.cycle(runtime)
    assert json.loads(runtime.calls[0][0].splitlines()[-1])["evidence"] == proof


def area_config(tmp_path):
    path = tmp_path / "ghost-map.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    market="italy",
                    region="Emilia-Romagna",
                    segment="restaurants",
                    query="osteria",
                    language="it",
                    country="it",
                    lat=44.49,
                    lon=11.34,
                    radiusKm=2,
                )
            ]
        )
    )
    return path


def test_research_cycle_runs_once(host, tmp_path, monkeypatch):
    from sdr_core import ghost_browser

    area_config(tmp_path)
    calls = []

    def collect(directory, area, guard, select):
        guard()
        calls.append(area)
        row = candidate(1, emails=(), contact_status=ghost_browser.ContactStatus.NONE)
        assert select({"place": row}) == ["place"]
        return (candidate(1),), False

    monkeypatch.setattr(ghost_browser, "collect", collect)
    runtime = answer({})
    assert host.cycle(runtime).status == "completed"
    assert not runtime.calls and len(calls) == 1
    assert host.cycle(answer({"k1": admit(1)})).status == "completed"
    snap = host.store.read()
    assert len(snap.crm.prospects) == len(snap.crm.prospecting) == 1
    assert rebuild(snap.ledger.values()) == snap.crm


def test_provider_hold_does_not_repeat(host, tmp_path, monkeypatch):
    from sdr_core import ghost_browser

    area_config(tmp_path)
    calls = []

    def failure(*args):
        calls.append(1)
        raise ValueError("blocked")

    monkeypatch.setattr(ghost_browser, "collect", failure)
    for _ in range(2):
        host.cycle(answer({}))
    assert calls == [1]
    assert not host.store.read().crm.prospecting


def test_extension_worker(host, tmp_path, monkeypatch):
    """Use a real release with synthetic handlers and no external searches."""
    import os
    import shutil
    from contextlib import contextmanager

    from sdr_core import ghost_browser

    if not (archive := os.environ.get("SDR_GHOST_ZIP")):
        pytest.skip("set SDR_GHOST_ZIP to the pinned public release")
    shutil.copyfile(archive, tmp_path / ghost.ZIP)
    area_config(tmp_path)
    original = ghost_browser.browser

    @contextmanager
    def fixture(directory):
        with original(directory) as worker:
            worker.evaluate("""async () => {
                const h=(await sdrCore()).engine.deps.handlers;
                const base={key:"cid:1",source:"maps",title:"Trattoria 1",city:"Bologna",
                  countryCode:"IT",latitude:44.49,longitude:11.34,website:"https://trattoria1.example"};
                const step=place=>({outcome:"ok",places:[place],reviews:[],spawn:[],events:[],
                                    next:{tag:"done"}});
                h.cell={run:async()=>step(base)};
                h["site-email"]={run:async()=>step({...base,emailStatus:"found",
                    emails:["info@trattoria1.example"],emailContacts:[{kind:"generic",
                      sourceUrl:base.website+"/contact",address:"info@trattoria1.example"}]})};
            }""")
            yield worker

    monkeypatch.setattr(ghost_browser, "browser", fixture)
    assert host.cycle(answer({})).status == "completed"
    snap = host.store.read()
    (item,) = checkpoint.pending(host.store, snap, NOW)
    (row,) = item.remaining(snap)
    assert row.emails == candidate(1).emails
    assert host.cycle(answer({row.key: admit(1)})).status == "completed"
    assert len(host.store.read().crm.prospecting) == 1
