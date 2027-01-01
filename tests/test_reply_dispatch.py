import json
import shutil
from datetime import timedelta

import pytest
from test_delivery_cycle import setup
from test_ghost import area_config
from test_prospect_source import admit, candidate, execute
from test_quota import publish, sample
from test_research_batches import NOW, answer
from test_sequence import EXAMPLE, local

from sdr_core.adapters.prospect_source import checkpoint
from sdr_core.adapters.runtime import FakeRuntime
from sdr_core.core.codec import encode
from sdr_core.core.commands import rebuild
from sdr_core.core.model import CommandRejected
from sdr_core.delivery import demo
from sdr_core.delivery.mail import copy_id
from sdr_core.lanes.cycle import run_once
from sdr_core.lanes.queue import Lane, PendingReply, ReplyState, Snapshot
from sdr_core.profile import ProfileError, load_profile


@pytest.fixture
def profile(tmp_path):
    path = shutil.copytree(EXAMPLE, tmp_path / "profile")
    with (path / "profile.toml").open("a") as out:
        out.write(
            '\n[reply_window]\nstart = "08:00"\nend = "22:00"\n[web_search]\nlanguage = "en"\n'
        )
    return path


def test_window_includes_send_hours(profile):
    path = profile / "profile.toml"
    path.write_text(path.read_text().replace('"08:00"', '"10:00"'))
    with pytest.raises(ProfileError):
        load_profile(profile)


@pytest.mark.parametrize("hour", ["07:59", "22:00"])
def test_sleep_before_mailbox_or_report(tmp_path, profile, hour):
    (tmp_path / "active").touch()
    now = local("2026-12-14 " + hour)

    def unexpected():
        pytest.fail("read outside reply hours")

    assert (
        run_once(
            tmp_path, profile, unexpected, FakeRuntime(), lambda: now, before_pause=unexpected
        ).status
        == "idle"
    )


@pytest.mark.parametrize("when", ["2026-12-14 08:00", "2026-12-19 10:00", "2026-12-25 21:59"])
def test_only_agent_replies_even_from_stale_snapshot(tmp_path, profile, when):
    (tmp_path / "active").touch()
    now = local(when)
    runtime = FakeRuntime()

    def run(replies=()):
        queue = Snapshot(
            replies=replies,
            sendable_now=1,
            new_contacts=("cold",),
            reminders=("due",),
            report_due=True,
            need_prospects=True,
        )
        return run_once(tmp_path, profile, lambda: queue, runtime, lambda: now)

    assert run().status == "idle"
    assert run((PendingReply("a", ReplyState.AGENT),)).lane == Lane.REPLIES
    if when.endswith("21:59"):
        assert runtime.calls[0][2] == timedelta(minutes=1)


@pytest.mark.parametrize("expire", [False, True])
def test_ready_reply_breaks_stall_on_weekend_and_expires(tmp_path, profile, expire):
    host, box = setup(tmp_path, profile)
    demo.seed(host.store, host.rules)
    (tmp_path / "active").touch()
    runtime = demo.offline()
    assert host.cycle(runtime).status == "completed"
    now = local("2027-02-06 20:00")
    host.clock = box._clock = lambda: now
    incoming = box.deliver(
        host.mail.sender,
        "INBOX",
        message_id="<reply@glass-bay.example>",
        sender=(box.sent[0].to,),
        to=(host.mail.sender,),
        date=now,
        in_reply_to=box.sent[0].message_id,
        body="Can you tell us more?",
        subject="Dining room",
    )
    for _ in range(3):
        assert host.cycle(runtime).lane == Lane.REPLIES
    assert host.cycle(runtime).status == "stalled"
    pid = next(iter(host.checked().crm.prospects))
    execute(
        host.store,
        "prepare_reply",
        now,
        outreachId="answer",
        prospectId=pid,
        messageId=copy_id(incoming.message_id),
        body="We can suggest a layout.",
        to=box.sent[0].to,
    )
    if expire:
        now = local("2027-02-06 22:00")
        with pytest.raises(CommandRejected, match="reply window"):
            host.dispatch("answer")
        now = local("2027-02-07 08:00")
    assert host.cycle(runtime).status == "completed"
    assert box.sent[1].thread.in_reply_to == incoming.message_id
    snap = host.checked()
    assert rebuild(snap.ledger.values()) == snap.crm


@pytest.fixture
def service(tmp_path, profile):
    return research_host(tmp_path, profile)


def research_host(tmp_path, profile):
    host, _ = setup(tmp_path, profile, NOW)
    execute(host.store, "configure_operations", NOW, **encode(host.rules))
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=NOW))
    return host


def findings(*rows):
    return {"sources": ["https://directory.example/area"], "candidates": encode(rows)}


@pytest.mark.parametrize("count", [0, 1])
def test_web_stages_before_review_and_replays(service, count):
    runtime = answer(findings(*([candidate(1)] if count else [])))
    assert service.cycle(runtime).status == "completed"
    assert "Search public web" in runtime.calls[0][0]
    snap = service.checked()
    assert not snap.crm.prospects and not snap.crm.prospecting
    (item,) = checkpoint.pending(service.store, snap, NOW)
    verdicts = {item.lot.candidates[0].key: admit(1)} if count else {}
    assert service.cycle(answer(verdicts)).status == "completed"
    snap = service.checked()
    assert len(snap.crm.prospects) == count
    assert "directory.example" in snap.crm.prospecting[0].evidence
    assert rebuild(snap.ledger.values()) == snap.crm


def test_reduced_quota_and_failed_attempt_rotation(service, tmp_path):
    runtime = answer({"sources": [], "candidates": []})
    publish(tmp_path, sample(49, 60, NOW))
    service.cycle(runtime)
    assert not runtime.calls
    publish(tmp_path, sample(now=NOW))
    for _ in range(2):
        assert service.cycle(runtime).status == "blocked"
    markets = [json.loads(call[0].splitlines()[-1])["slot"]["market"] for call in runtime.calls]
    assert len(set(markets)) == 2
    assert not service.checked().crm.prospecting


def test_mapped_slot_reserved_for_ghost(service, tmp_path, monkeypatch):
    area_config(tmp_path)
    calls = []

    def collect(directory, area, guard, select):
        calls.append(area.market)
        return (candidate(1),), False

    monkeypatch.setattr("sdr_core.ghost_browser.collect", collect)
    runtime = answer(findings())
    assert service.cycle(runtime).status == "completed"
    assert calls == ["italy"] and not runtime.calls
    assert service.cycle(answer({"k1": admit(1)})).status == "completed"
    assert service.cycle(runtime).status == "completed"
    assert json.loads(runtime.calls[0][0].splitlines()[-1])["slot"]["market"] != "italy"


def test_recheck_quota_before_staging(service, tmp_path):
    runtime = answer(findings(candidate(1)))
    run = runtime.run

    def intervene(*args):
        publish(tmp_path, sample(now=NOW, reached=True))
        return run(*args)

    runtime.run = intervene
    assert service.cycle(runtime).status == "blocked"
    assert not checkpoint.pending(service.store, service.checked(), NOW)
    assert not service.checked().crm.prospecting


def test_closed_send_window_keeps_first_contact_pending(tmp_path, profile):
    host, box = setup(tmp_path, profile)
    demo.seed(host.store, host.rules)
    (tmp_path / "active").touch()
    now = local("2027-02-01 19:00")
    host.clock = box._clock = lambda: now
    runtime = demo.offline()
    assert host.cycle(runtime).status == "idle"
    assert not runtime.calls and not box.sent and not host.checked().crm.outbox


@pytest.fixture
def priority(profile, tmp_path):
    with (profile / "profile.toml").open("a") as out:
        out.write("web_first = true\n")
    host = research_host(tmp_path, profile)
    path = area_config(tmp_path)
    template = json.loads(path.read_text())[0]
    slots = host._lane_queue(host.checked(), NOW).details["prospectingDue"]
    path.write_text(
        json.dumps(
            [
                dict(template, market=s["market"], region=s["nextRegion"], segment=s["segment"])
                for s in slots
            ]
        )
    )
    return host


def test_web_first_covers_mapped_markets_before_source_review(priority):
    runtime = answer(findings())
    for _ in range(3):
        assert priority.cycle(runtime).status == "completed"
    assert [json.loads(c[0].splitlines()[-1])["slot"]["market"] for c in runtime.calls] == [
        "italy",
        "europe",
        "usa",
    ]
    assert len(checkpoint.pending(priority.store, priority.checked(), NOW)) == 3
    assert priority.cycle(runtime).status == "completed"
    assert len(priority.checked().crm.prospecting) == 1


def test_web_first_respects_hold_and_pending_review(priority, tmp_path):
    from sdr_core.adapters.prospect_source import SourceState, SourceStatus
    from sdr_core.ghost_browser import areas

    italy, europe, _ = areas(tmp_path / "ghost-map.json")
    (tmp_path / f"ghost-{italy.request(NOW.date()).id}.json").write_text('{"state":"hold"}')
    checkpoint.stage(
        priority.store, europe.request(NOW.date()), SourceState(SourceStatus.DONE), NOW
    )
    runtime = answer(findings())
    assert priority.cycle(runtime).status == "completed"
    assert json.loads(runtime.calls[0][0].splitlines()[-1])["slot"]["market"] == "usa"


def test_research_priority_preserves_category_cursor(tmp_path):
    from sdr_core.lanes.batches import Category, Collection, assign

    queue = Snapshot(to_review=("r",), to_classify=("c",))
    sources = {"R-1": ("q",)}

    def choose(view, collect=False, limit=2):
        return assign(tmp_path, view, limit, sources, collect=collect, web_first=True)

    assert choose(queue).category == Category.REVIEW
    busy = Snapshot(to_research=("a", "b"), to_review=("r",), to_classify=("c",))
    assert isinstance(choose(busy, True), Collection)
    assert choose(busy, True, 1).ids == ("a",)
    assert choose(busy, False, 1).ids == ("b",)
    assert choose(queue).category == Category.SOURCE
    assert choose(queue).category == Category.CLASSIFY


def test_web_result_cannot_replace_new_hold(priority, tmp_path):
    from sdr_core.ghost_browser import areas

    italy = areas(tmp_path / "ghost-map.json")[0]
    runtime = answer(findings())
    run = runtime.run

    def intervene(*args):
        (tmp_path / f"ghost-{italy.request(NOW.date()).id}.json").write_text('{"state":"hold"}')
        return run(*args)

    runtime.run = intervene
    assert priority.cycle(runtime).status == "blocked"
    assert not checkpoint.pending(priority.store, priority.checked(), NOW)
    assert not priority.checked().crm.prospecting


@pytest.fixture
def extra_host(tmp_path, profile):
    with (profile / "profile.toml").open("a") as out:
        out.write('[web_search.extra]\nmarkets = ["italy", "europe"]\n')
    return research_host(tmp_path, profile)


def complete_scheduled(host):
    runtime = answer(findings())
    for _ in range(6):
        assert host.cycle(runtime).status == "completed"
    assert len(runtime.calls) == 3
    assert len(host.checked().crm.prospecting) == 3


def test_extra_round_trip(extra_host, tmp_path):
    host = extra_host
    complete_scheduled(host)
    publish(tmp_path, sample(50, 50, NOW))
    assert host.cycle(answer(findings(candidate(1)))).status == "completed"
    snap = host.checked()
    attempt = snap.crm.prospecting[-1]
    assert attempt.extra.short_remaining == 50
    assert (
        attempt.region != snap.crm.prospecting[0].region
        or snap.crm.prospecting[0].market != attempt.market
    )
    (item,) = checkpoint.pending(host.store, snap, NOW)
    verdict = answer({item.lot.candidates[0].key: admit(1)})
    publish(tmp_path, sample(49, 90, NOW))
    host.cycle(verdict)
    assert not verdict.calls
    publish(tmp_path, sample(now=NOW))
    assert host.cycle(verdict).status == "completed"
    snap = host.checked()
    block = snap.crm.prospecting[-1]
    assert block.extra == attempt.extra and block.request_id == item.lot.request.id
    assert block.prospect_ids == tuple(snap.crm.prospects) and len(block.prospect_ids) == 1
    assert rebuild(snap.ledger.values()) == snap.crm
    assert host.store.execute(snap.revision, snap.ledger[item.lot.close_id].command).replayed
    runtime = answer({})
    host.cycle(runtime)
    assert "record_dossier" in runtime.calls[0][0]


def test_empty_extras_rotate_and_stop(extra_host, tmp_path):
    host = extra_host
    complete_scheduled(host)
    runtime = answer(findings())
    for _ in range(5):
        host.cycle(runtime)
    blocks = host.checked().crm.prospecting
    assert len(runtime.calls) == 2
    assert [b.market for b in blocks if b.extra] == ["italy", "europe"]
    assert all(b.request_id for b in blocks)
    assert len({(b.market, b.region) for b in blocks}) == 5
    assert not checkpoint.pending(host.store, host.checked(), NOW)


def test_extra_before_schedule_reserves_region_even_on_override(extra_host, tmp_path):
    host = extra_host
    early = local("2026-12-14 10:00")
    host.clock = lambda: early
    publish(tmp_path, sample(now=early))
    for _ in range(2):
        host.cycle(answer({}))
    blocks = host.checked().crm.prospecting
    assert len(blocks) == 2 and all(b.extra for b in blocks)
    host.clock = lambda: NOW
    publish(tmp_path, sample(now=NOW))
    with pytest.raises(CommandRejected, match="reserved"):
        execute(
            host.store,
            "record_prospecting",
            NOW,
            market=blocks[0].market,
            day=NOW.date().isoformat(),
            region=blocks[0].region,
            prospectIds=[],
            evidence="No matches",
            regionReason="Manual selection",
        )
    assert host.cycle(answer(findings())).status == "completed"
    assert checkpoint.pending(host.store, host.checked(), NOW)[0].lot.request.market == "italy"


def test_external_addition_stops_pending_extra(extra_host):
    from test_research_batches import add

    host = extra_host
    complete_scheduled(host)
    host.cycle(answer(findings(candidate(1))))
    (item,) = checkpoint.pending(host.store, host.checked(), NOW)
    for n in range(2, 9):
        add(host, n)
    snap = host.checked()
    with pytest.raises(CommandRejected, match="daily limit"):
        checkpoint.accept(host.store, snap, item, {item.lot.candidates[0].key: admit(1)}, NOW)
    assert host.checked().crm == snap.crm
    assert not checkpoint.pending(host.store, snap, NOW)
    assert not host._lane_queue(snap, NOW).details["extraSearch"]


def test_disabled_source_filters_open_review_and_rows_before_cut(extra_host, tmp_path):
    from test_research_batches import add

    from sdr_core.adapters.prospect_source import SourceState, SourceStatus
    from sdr_core.ghost_browser import areas

    host = extra_host
    path = area_config(tmp_path)
    request = areas(path)[0].request(NOW.date())
    checkpoint.stage(
        host.store,
        request,
        SourceState(SourceStatus.DONE, candidates=(candidate(55, key="gm2-test"),)),
        NOW,
    )
    for n in range(21):
        add(host, n, sourceKey=f"gm2-{n}", segment="restaurants")
    visible = add(host, 30, segment="restaurants")
    snap = host.checked()
    (item,) = checkpoint.pending(host.store, snap, NOW)
    path.write_text('{"enabled":false}')
    assert not checkpoint.pending(host.store, snap, NOW)
    assert host._lane_queue(snap, NOW).to_research == (visible,)
    with pytest.raises(CommandRejected, match="disabled"):
        checkpoint.accept(host.store, snap, item, {}, NOW)
    assert item.path(host.store).exists()


def test_priority_before_cut(extra_host):
    from samples import research
    from test_research_batches import add
    from test_sequence import CHOICES

    host = extra_host
    for n in range(22):
        pid = add(host, n, segment="restaurants")
        execute(
            host.store,
            "record_dossier",
            NOW,
            prospectId=pid,
            research=encode(research()),
            choices=CHOICES if n == 21 else CHOICES | {"rooms": "none"},
        )
    later = NOW + timedelta(days=140)

    def queue():
        return host._lane_queue(host.checked(), later)

    assert queue().to_research == (pid,)
    assert queue().details["toResearch"][0]["priority"] == "resume"
    new = add(host, 30, segment="restaurants")
    assert queue().to_research == (new,)


def test_scheduled_admission_and_manual_additions_share_target(extra_host):
    from test_research_batches import add

    host = extra_host
    host.cycle(answer(findings(candidate(1))))
    for _ in range(2):
        host.cycle(answer(findings()))
    for _ in range(3):
        host.cycle(
            answer(
                {
                    item.lot.candidates[0].key: admit(1)
                    for item in checkpoint.pending(host.store, host.checked(), NOW)
                    if item.lot.candidates
                }
            )
        )
    assert len(host.checked().crm.prospects) == 1
    for n in range(2, 7):
        add(host, n)
    snap = host.checked()
    slot = host._lane_queue(snap, NOW).details["extraSearch"]
    assert slot["room"] == 1
    add(host, 7)
    assert not host._lane_queue(host.checked(), NOW).details["extraSearch"]
    with pytest.raises(CommandRejected, match="no longer available"):
        execute(
            host.store,
            "start_extra_search",
            NOW,
            id="attempt",
            market=slot["market"],
            region=slot["nextRegion"],
            segment=slot["segment"],
            observedAt=NOW.isoformat(),
            shortRemaining=90,
            longRemaining=90,
            shortReset=(NOW + timedelta(hours=1)).isoformat(),
            longReset=(NOW + timedelta(days=1)).isoformat(),
        )


@pytest.mark.parametrize("balance", [None, 49])
def test_extra_requires_both_observed_windows(extra_host, tmp_path, balance):
    host = extra_host
    complete_scheduled(host)
    publish(tmp_path, sample(90, balance, NOW) if balance else {})
    runtime = answer(findings())
    host.cycle(runtime)
    assert not runtime.calls and not any(b.extra for b in host.checked().crm.prospecting)


def test_pending_extra_shrinks_to_remaining_room(extra_host):
    from test_research_batches import add

    host = extra_host
    complete_scheduled(host)
    host.cycle(answer(findings(candidate(1), candidate(2))))
    (item,) = checkpoint.pending(host.store, host.checked(), NOW)
    for n in range(3, 9):
        add(host, n)
    votes = {c.key: admit(n) for n, c in enumerate(item.lot.candidates, 1)}
    assert host.cycle(answer(votes)).status == "completed"
    snap = host.checked()
    assert len(snap.crm.prospects) == 7
    assert len(snap.crm.prospecting[-1].prospect_ids) == 1
    assert not checkpoint.pending(host.store, snap, NOW)
    assert rebuild(snap.ledger.values()) == snap.crm


def test_pending_extra_waits_when_stock_recovers(tmp_path, profile):
    from samples import research
    from test_research_batches import add
    from test_sequence import CHOICES

    from sdr_core.delivery.research import run
    from sdr_core.lanes.quota import capacity

    path = profile / "profile.toml"
    path.write_text(
        path.read_text().replace("[15, 25, 35, 40]", "[1]")
        + '\n[web_search.extra]\nmarkets = ["italy"]\n'
    )
    host = research_host(tmp_path, profile)
    complete_scheduled(host)
    host.cycle(answer(findings(candidate(1))))
    (item,) = checkpoint.pending(host.store, host.checked(), NOW)
    for n in range(2, 5):
        pid = add(host, n, segment="restaurants")
        execute(
            host.store,
            "record_dossier",
            NOW,
            prospectId=pid,
            research=encode(research()),
            choices=CHOICES,
        )
    snap = host.checked()
    assert not host._lane_queue(snap, NOW).need_prospects
    votes = {item.lot.candidates[0].key: admit(1)}
    runtime = answer(votes)
    run(host, runtime, tmp_path, capacity(tmp_path, NOW)[1], [])
    assert not runtime.calls
    with pytest.raises(CommandRejected, match="no extra prospects"):
        checkpoint.accept(host.store, snap, item, votes, NOW)
    assert host.checked().crm == snap.crm
