"""The source contract, its fake, and the path from a finished request to CRM commands."""

import shutil
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.prospect_source import (
    Candidate,
    FakeSource,
    Lot,
    ResumeApproval,
    ResumeRefused,
    SourceRequest,
    SourceState,
    SourceStatus,
    resume,
    settle,
    survivors,
)
from sdr_core.core.candidates import VerdictsRejected
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, rebuild
from sdr_core.core.model import (
    CheckOutcome,
    CommandRejected,
    ContactStatus,
    Outcome,
    SegmentId,
    SourceKey,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospecting import pending_contact_checks
from sdr_core.core.store import Store

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles/corvino-labs"
SCREENING = '\n[screening]\nexcluded_companies = ["Golden Fork"]\n'


@pytest.fixture(scope="module")
def rules(tmp_path_factory):
    directory = tmp_path_factory.mktemp("profile") / "profile"
    shutil.copytree(EXAMPLE, directory)
    with (directory / "profile.toml").open("a", encoding="utf-8") as file:
        file.write(SCREENING)
    return OperationsProfile.load(directory)


@pytest.fixture
def now(rules):
    return datetime(2026, 12, 14, 16, tzinfo=rules.profile.calendar.tz)


@pytest.fixture
def store(tmp_path, rules, now):
    store = Store(tmp_path / "data")
    store.execute(0, Command("configure", "configure_operations", now, encode(rules)))
    return store


def request(**changes):
    values = {
        "day": datetime(2026, 12, 14).date(),
        "market": "italy",
        "region": "Emilia-Romagna",
        "segment": SegmentId("restaurants"),
        "query": "osteria",
        "language": "it",
    }
    return SourceRequest(**(values | changes))


def candidate(number, **changes):
    values = {
        "key": SourceKey(f"k{number}"),
        "name": f"Trattoria {number}",
        "website": f"https://trattoria{number}.example",
        "city": "Bologna",
        "country": "IT",
        "emails": (f"info@trattoria{number}.example",),
        "contact_status": ContactStatus.FOUND,
    }
    return Candidate(**(values | changes))


def admit(number):
    return {
        "decision": "admit",
        "email": f"info@trattoria{number}.example",
        "source": f"https://trattoria{number}.example/contact",
        "evidence": "Renovated dining room, announced in November",
    }


def execute(store, kind, now, **payload):
    command = Command(f"{kind}-{store.read().revision}", kind, now, payload)
    return store.execute(store.read().revision, command)


# The source contract


def test_request_id_follows_the_content():
    assert request().id == request().id
    assert request().id != request(attempt=2).id
    assert request().id != request(region="Lombardia").id
    for bad in ({"attempt": 0}, {"attempt": 100}, {"language": "IT"}, {"query": " "}):
        with pytest.raises(ValueError):
            request(**bad)


def test_an_expired_request_repeats_without_a_second_search():
    source = FakeSource([candidate(1)])
    source.available = False
    assert source.submit(request()).status is SourceStatus.UNAVAILABLE
    assert not source.runs
    source.available = True
    first = source.submit(request())
    assert source.submit(request()) == first == source.poll(request().id)
    assert first.status is SourceStatus.DONE and first.candidates == (candidate(1),)
    assert source.runs == [request()]
    source.submit(request(attempt=2))
    assert len(source.runs) == 2


def test_a_paused_request_resumes_once_with_approval_for_that_request():
    source = FakeSource([candidate(1)])
    source.submit(request())
    source.hold(request().id, SourceStatus.PAUSED)
    approval = ResumeApproval(request().id, "operator")
    for wrong in (None, ResumeApproval(request(attempt=2).id, "operator")):
        with pytest.raises(ResumeRefused, match="approval"):
            resume(source, request(), wrong)
    assert source.poll(request().id).status is SourceStatus.PAUSED
    assert resume(source, request(), approval).status is SourceStatus.DONE
    source.hold(request().id, SourceStatus.PAUSED)
    with pytest.raises(ResumeRefused, match="already resumed"):
        resume(source, request(), approval)
    with pytest.raises(ValueError, match="operator"):
        ResumeApproval(request().id, " ")


def test_a_provider_block_is_never_resumed():
    source = FakeSource([candidate(1)])
    source.submit(request())
    source.hold(request().id, SourceStatus.BLOCKED, "rate limited")
    with pytest.raises(ResumeRefused, match="rate limited"):
        resume(source, request(), ResumeApproval(request().id, "operator"))
    assert source.poll(request().id) == SourceState(SourceStatus.BLOCKED, "rate limited")
    # The fake behaves as the contract asks of a provider adapter: a block is final.
    with pytest.raises(ValueError, match="stays blocked"):
        source.hold(request().id, SourceStatus.PAUSED)
    with pytest.raises(ValueError, match="cannot resume"):
        source.resume(request().id)
    again = request(attempt=2)
    source.submit(again)
    with pytest.raises(ResumeRefused, match="nothing to resume"):
        resume(source, again, ResumeApproval(again.id, "operator"))


def test_source_state_rejects_impossible_reports():
    with pytest.raises(ValueError, match="reason"):
        SourceState(SourceStatus.BLOCKED)
    with pytest.raises(ValueError, match="reason"):
        SourceState(SourceStatus.PAUSED, "consent page")
    with pytest.raises(ValueError, match="finished"):
        SourceState(SourceStatus.RUNNING, candidates=(candidate(1),))
    with pytest.raises(ValueError, match="twice"):
        SourceState(SourceStatus.DONE, candidates=(candidate(1), candidate(1)))
    with pytest.raises(ValueError, match="negative"):
        SourceState(SourceStatus.PAUSED, resumes=-1)
    with pytest.raises(ValueError, match="attempt"):
        request(attempt=True)


# From a finished request to the CRM


def lot_of(*candidates):
    return Lot(request(), tuple(candidates))


def test_only_survivors_reach_the_judge_and_admission_closes_the_block(store, rules, now):
    lot = lot_of(
        candidate(1),
        candidate(2, name="Golden Fork"),
        candidate(3, country="FR"),
        candidate(4, emails=(), contact_status=ContactStatus.NO_EMAIL),
        candidate(5),
        candidate(6),
    )
    assert [c.key for c in survivors(store, rules, lot)] == ["k1", "k5", "k6"]
    verdicts = {"k1": admit(1), "k5": {"decision": "discard"}, "k6": {"decision": "verify"}}
    result = settle(store, rules, lot, verdicts, now)
    snapshot = store.read()
    (prospect,) = snapshot.crm.prospects.values()
    assert (prospect.name, prospect.city, prospect.country) == ("Trattoria 1", "Bologna", "IT")
    assert prospect.source_key == "k1" and prospect.segment == "restaurants"
    assert [contact.email for contact in prospect.contacts] == ["info@trattoria1.example"]
    (block,) = snapshot.crm.prospecting
    assert block.prospect_ids == (prospect.id,) and block.request_id == lot.request.id
    assert block.screening == {
        Outcome.EXCLUDED: 1,
        Outcome.VERIFY_DATA: 1,
        Outcome.VERIFY_CONTACT: 1,
        Outcome.ADMITTED: 1,
        Outcome.DISCARDED: 1,
        Outcome.VERIFY: 1,
    }
    assert "https://trattoria1.example/contact" in block.evidence
    assert result.result["prospects"] == 1 and result.result["contactChecks"] == 1
    assert rebuild(snapshot.ledger.values()) == snapshot.crm


def test_a_lot_with_no_candidates_closes_with_zero_results(store, rules, now):
    result = settle(store, rules, lot_of(), {}, now)
    snapshot = store.read()
    assert not snapshot.crm.prospects and not snapshot.crm.contact_checks
    assert snapshot.crm.prospecting[0].screening == {}
    assert result.result["prospects"] == 0
    again = settle(store, rules, lot_of(), {}, now + timedelta(minutes=5))
    assert again.replayed and again.result == result.result
    assert store.read().revision == snapshot.revision


@pytest.mark.parametrize(
    "verdicts",
    [
        None,
        {"k1": admit(1)},
        {"k1": admit(1), "k2": {}},
        {"k1": admit(1), "k2": admit(2) | {"email": "other@trattoria2.example"}},
        {"k1": admit(1), "k2": admit(2) | {"source": "https://directory.example/2"}},
        {"k1": admit(1), "k2": admit(2) | {"evidence": ""}},
    ],
)
def test_partial_or_invalid_verdicts_change_nothing(store, rules, now, verdicts):
    before = store.read()
    with pytest.raises(VerdictsRejected):
        settle(store, rules, lot_of(candidate(1), candidate(2)), verdicts, now)
    assert store.read() == before


def test_a_command_the_crm_would_refuse_changes_nothing(store, rules, now):
    before = store.read()
    yesterday = Lot(request(day=now.date() - timedelta(days=1)), (candidate(1),))
    with pytest.raises(CommandRejected, match="local date"):
        settle(store, rules, yesterday, {"k1": admit(1)}, now)
    elsewhere = Lot(request(region="Lazio"), (candidate(1),))
    with pytest.raises(CommandRejected, match="region_reason"):
        settle(store, rules, elsewhere, {"k1": admit(1)}, now)
    assert store.read() == before
    settle(store, rules, elsewhere, {"k1": admit(1)}, now, region_reason="Trade fair this week")
    assert store.read().crm.prospecting[0].region == "Lazio"


def test_a_lost_commit_repeats_without_a_duplicate(store, rules, now):
    lot = lot_of(candidate(1), candidate(2))
    verdicts = {"k1": admit(1), "k2": admit(2)}

    class LosesTheAnswer(Store):
        def execute(self, revision, command):
            super().execute(revision, command)
            raise TimeoutError

    with pytest.raises(TimeoutError):
        settle(LosesTheAnswer(store.directory), rules, lot, verdicts, now)
    snapshot = store.read()
    # Even on a later day, when the block could no longer be recorded, the retry replays.
    for later in (now + timedelta(minutes=1), now + timedelta(days=2)):
        again = settle(store, rules, lot, verdicts, later)
        assert again.replayed and again.result["prospects"] == 2
    assert store.read() == snapshot
    assert sorted(p.source_key for p in snapshot.crm.prospects.values()) == ["k1", "k2"]
    assert snapshot.crm.prospecting[0].screening == {Outcome.ADMITTED: 2}
    assert snapshot.crm.prospecting[0].evidence.count("https://trattoria") == 2
    assert rebuild(snapshot.ledger.values()) == snapshot.crm


def test_a_refused_admission_leaves_no_prospect_of_the_lot(store, rules, now):
    execute(store, "add_prospect", now, name="Other", contacts=[{"email": "x@other.example"}])
    before = store.read()
    # The second admission is refused inside the command: the first must not survive it.
    clash = candidate(2, emails=("info@trattoria2.example", "x+tag@other.example"))
    lot = lot_of(candidate(1), clash)
    assert [c.key for c in survivors(store, rules, lot)] == ["k1"]
    block = {
        "market": "italy",
        "day": now.date().isoformat(),
        "region": "Emilia-Romagna",
        "evidence": "Source request",
        "requestId": "R-1",
    }
    one = {"name": "A", "contacts": [{"email": "a@a.example"}], "sourceKey": "k1"}
    two = {"name": "B", "contacts": [{"email": "x@other.example"}], "sourceKey": "k2"}
    for admissions, ids, reason in [
        ([one, two], [], "already belongs"),
        ([one], [], "exactly the prospects"),
        ([one | {"sourceKey": None}], [], "source key"),
    ]:
        payload = {"admissions": admissions, "block": block | {"prospectIds": ids}}
        with pytest.raises(CommandRejected, match=reason):
            execute(store, "record_source_lot", now, **payload)
    with pytest.raises(CommandRejected, match="names its request"):
        lot_block = block | {"prospectIds": [], "requestId": None}
        execute(store, "record_source_lot", now, admissions=[], block=lot_block)
    assert store.read() == before


def test_a_suppression_after_the_review_removes_the_candidate(store, rules, now):
    lot = lot_of(candidate(1), candidate(2))
    assert len(survivors(store, rules, lot)) == 2
    execute(
        store,
        "suppress_recipient",
        now,
        address="info@trattoria2.example",
        reason="opt_out",
        evidence="Asked by phone",
    )
    assert [c.key for c in survivors(store, rules, lot)] == ["k1"]
    settle(store, rules, lot, {"k1": admit(1), "k2": admit(2)}, now)
    crm = store.read().crm
    assert [p.source_key for p in crm.prospects.values()] == ["k1"]
    assert crm.prospecting[0].screening == {Outcome.DUPLICATE: 1, Outcome.ADMITTED: 1}


def test_a_suppression_committed_during_settle_restarts_the_screening(store, rules, now):
    lot = lot_of(candidate(1), candidate(2))

    class RacingWriter(Store):
        raced = False

        def execute(self, revision, command):
            if not self.raced:
                type(self).raced = True
                payload = {
                    "address": "info@trattoria2.example",
                    "reason": "refusal",
                    "evidence": "Reply received during the lot",
                }
                super().execute(revision, Command("race", "suppress_recipient", now, payload))
            return super().execute(revision, command)

    settle(RacingWriter(store.directory), rules, lot, {"k1": admit(1), "k2": admit(2)}, now)
    crm = store.read().crm
    assert [p.source_key for p in crm.prospects.values()] == ["k1"]
    assert crm.prospecting[0].screening == {Outcome.DUPLICATE: 1, Outcome.ADMITTED: 1}


def test_the_same_candidates_in_a_later_request_are_duplicates(store, rules, now):
    settle(store, rules, lot_of(candidate(1)), {"k1": admit(1)}, now)
    tomorrow = now + timedelta(days=1)
    later = Lot(request(day=tomorrow.date(), region="Lombardia"), (candidate(1),))
    assert not survivors(store, rules, later)
    settle(store, rules, later, {}, tomorrow)
    crm = store.read().crm
    assert len(crm.prospects) == 1
    assert crm.prospecting[1].screening == {Outcome.DUPLICATE: 1}


def test_settle_needs_the_configured_profile(store, rules, now):
    other = OperationsProfile.load(EXAMPLE)
    with pytest.raises(ValueError, match="profile differs"):
        settle(store, other, lot_of(), {}, now)
    with pytest.raises(ValueError, match="unknown market"):
        survivors(store, rules, Lot(request(market="mars"), ()))
    with pytest.raises(ValueError, match="no country"):
        survivors(store, rules, Lot(request(market="usa"), ()))
    with pytest.raises(ValueError, match="is off"):
        survivors(store, rules, Lot(request(segment=SegmentId("music-schools")), ()))


# Contact checks


def test_contact_checks_outlive_the_block_and_closing_adds_no_prospect(store, rules, now):
    missing = candidate(1, emails=(), contact_status=ContactStatus.NO_EMAIL)
    broken = candidate(2, emails=("call us",), contact_status=ContactStatus.FOUND)
    settle(store, rules, lot_of(missing, broken), {}, now)
    crm = store.read().crm
    checks = {check.source_key: check for check in pending_contact_checks(crm)}
    first, second = checks["k1"], checks["k2"]
    assert (first.name, first.city, first.contact_status) == (
        "Trattoria 1",
        "Bologna",
        ContactStatus.NO_EMAIL,
    )
    assert second.emails == ("call us",)
    assert {first.request_id, second.request_id} == {request().id}
    assert not crm.prospects and crm.prospecting[0].prospect_ids == ()

    later = now + timedelta(days=3)
    closed = execute(store, "close_contact_check", later, checkId=first.id, outcome="unreachable")
    assert closed.result == {"checkId": first.id, "outcome": "unreachable"}
    crm = store.read().crm
    assert pending_contact_checks(crm) == (second,)
    assert crm.contact_checks[first.id].outcome is CheckOutcome.UNREACHABLE
    assert crm.contact_checks[first.id].closed_at == later
    assert not crm.prospects
    with pytest.raises(CommandRejected, match="already closed"):
        execute(store, "close_contact_check", later, checkId=first.id, outcome="recovered")
    with pytest.raises(CommandRejected, match="no contact check"):
        execute(store, "close_contact_check", later, checkId="V-NONE", outcome="excluded")
    execute(store, "close_contact_check", later, checkId=second.id, outcome="recovered")
    snapshot = store.read()
    assert not pending_contact_checks(snapshot.crm) and not snapshot.crm.prospects
    assert rebuild(snapshot.ledger.values()) == snapshot.crm


def test_block_counts_must_match_its_prospects_and_checks(store, now):
    block = {
        "market": "italy",
        "day": now.date().isoformat(),
        "region": "Emilia-Romagna",
        "prospectIds": [],
        "evidence": "Source request",
    }
    check = encode(candidate(1, emails=(), contact_status=ContactStatus.NO_EMAIL))
    cases = [
        ({"screening": {"duplicate": 1}}, "request_id"),
        ({"contactChecks": [check]}, "request_id"),
        ({"requestId": "R-1", "screening": {"admitted": 1}}, "admitted count"),
        ({"requestId": "R-1", "screening": {"duplicate": -1}}, "positive"),
        ({"requestId": "R-1", "screening": {"duplicate": 0}}, "positive"),
        ({"requestId": "R-1", "contactChecks": [check]}, "verify_contact count"),
        (
            {
                "requestId": "R-1",
                "screening": {"verify_contact": 2},
                "contactChecks": [check, check],
            },
            "already recorded",
        ),
        (
            {
                "requestId": "R-1",
                "screening": {"verify_contact": 1},
                "contactChecks": [encode(replace(candidate(1), city=None))],
            },
            "lacks",
        ),
        (
            {
                "requestId": "R-1",
                "screening": {"verify_contact": 1},
                "contactChecks": [encode(replace(candidate(1), name=" "))],
            },
            "lacks",
        ),
    ]
    before = store.read()
    for extra, reason in cases:
        with pytest.raises(CommandRejected, match=reason):
            execute(store, "record_prospecting", now, **block, **extra)
    with pytest.raises(ValueError, match="screening"):
        execute(store, "record_prospecting", now, **block, screening={"to_judge": 1})
    assert store.read() == before


def test_staged_partial_survives_restart_and_charges_original_day(store, rules, now):
    from sdr_core.adapters.prospect_source import stage
    from sdr_core.adapters.prospect_source.checkpoint import accept, pending
    from sdr_core.core.prospecting import due_blocks

    req = request()
    done = SourceState(SourceStatus.DONE, candidates=(candidate(1), candidate(2)))
    for state in (SourceState(SourceStatus.PAUSED), SourceState(SourceStatus.BLOCKED, "limit")):
        with pytest.raises(CommandRejected):
            stage(store, req, state, now)
    stage(store, req, done, now)
    snap = store.read()
    (item,) = pending(store, snap, now)
    with pytest.raises(CommandRejected):
        accept(store, snap, item, {"k3": admit(3)}, now)
    accept(store, snap, item, {"k1": admit(1)}, now)
    assert store.read() == snap
    tomorrow = now + timedelta(days=1)
    store = Store(store.directory)
    stage(store, req, done, tomorrow)
    with pytest.raises(CommandRejected):
        stage(store, req, replace(done, candidates=(candidate(2),)), tomorrow)
    (again,) = pending(store, snap, tomorrow)
    assert again.remaining(snap) == (candidate(2),)
    with pytest.raises(CommandRejected):
        accept(store, snap, again, {"k1": admit(1)}, tomorrow)
    accept(store, snap, again, {"k2": admit(2)}, tomorrow)
    closed = store.read()
    assert len(closed.crm.prospects) == 2
    assert {p.created_at for p in closed.crm.prospects.values()} == {tomorrow}
    (block,) = closed.crm.prospecting
    assert block.day == req.day
    assert any(b.market == req.market for b in due_blocks(rules.profile, (block,), tomorrow))
    assert rebuild(closed.ledger.values()) == closed.crm
    stage(store, req, done, tomorrow)
    assert not pending(store, closed, tomorrow)
    assert settle(store, rules, item.lot, {}, tomorrow).replayed
    assert store.read() == closed


def test_stale_partial_and_crash_before_commit(store, rules, now, monkeypatch):
    from sdr_core.adapters.prospect_source import checkpoint

    state = SourceState(SourceStatus.DONE, candidates=(candidate(1), candidate(2)))
    checkpoint.stage(store, request(), state, now)
    snap = store.read()
    (item,) = checkpoint.pending(store, snap, now)
    checkpoint.accept(store, snap, item, {"k1": admit(1)}, now)
    execute(
        store,
        "suppress_recipient",
        now,
        address=candidate(1).emails[0],
        reason="opt_out",
        evidence="Asked by phone",
    )
    snap = store.read()
    (item,) = checkpoint.pending(store, snap, now)
    assert item.remaining(snap) == (candidate(2),)

    def crash(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(checkpoint, "_settle", crash)
        with pytest.raises(OSError, match="interrupted"):
            checkpoint.accept(store, snap, item, {"k2": admit(2)}, now)
    assert store.read() == snap
    tomorrow = now + timedelta(days=1)
    (item,) = checkpoint.pending(store, snap, tomorrow)
    assert not item.remaining(snap)
    checkpoint.accept(store, snap, item, {}, tomorrow)
    closed = store.read()
    assert [p.source_key for p in closed.crm.prospects.values()] == ["k2"]
    assert closed.crm.prospecting[0].screening == {Outcome.DUPLICATE: 1, Outcome.ADMITTED: 1}
    assert not checkpoint.pending(store, closed, tomorrow)


def test_profile_change_withholds_partial(store, rules, now):
    from sdr_core.adapters.prospect_source import checkpoint

    state = SourceState(SourceStatus.DONE, candidates=(candidate(1), candidate(2)))
    checkpoint.stage(store, request(), state, now)
    snap = store.read()
    (item,) = checkpoint.pending(store, snap, now)
    checkpoint.accept(store, snap, item, {"k1": admit(1)}, now)
    execute(store, "configure_operations", now, **encode(OperationsProfile.load(EXAMPLE)))
    assert not checkpoint.pending(store, store.read(), now)
    with pytest.raises(CommandRejected):
        checkpoint.stage(store, request(), state, now)
    assert not store.read().crm.prospects


def test_later_market_slot_can_close_first(store, rules, now):
    from sdr_core.adapters.prospect_source import checkpoint

    state = SourceState(SourceStatus.DONE, candidates=(candidate(1),))
    checkpoint.stage(store, request(), state, now)
    tomorrow = now + timedelta(days=1)
    later = Lot(request(day=tomorrow.date()), ())
    settle(store, rules, later, {}, tomorrow)
    snap = store.read()
    (item,) = checkpoint.pending(store, snap, tomorrow)
    checkpoint.accept(store, snap, item, {"k1": admit(1)}, tomorrow)
    snap = store.read()
    assert [b.day for b in snap.crm.prospecting] == [tomorrow.date(), now.date()]
    assert rebuild(snap.ledger.values()) == snap.crm
