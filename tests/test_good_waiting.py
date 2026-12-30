"""A good account never waits in silence: one more look, a recorded pause, a named reason."""

import json
from dataclasses import replace

import pytest
from samples import research
from test_occasion_dates import OCCASION, at, day, flow_with, later
from test_qualification import begun, configured, queue, rules, study
from test_recipient_referrals import automatic
from test_referral_ends_sequence import accepted, ended, referred
from test_research_batches import CHOICES, answer, host_queue, publish, sample, setup
from test_sequence import BUYER, local
from test_sequence_integration import DUE, START, started

from sdr_core.core.codec import encode
from sdr_core.core.commands import rebuild
from sdr_core.core.deals import Deal
from sdr_core.core.model import CommandRejected, CrmState, MessageId
from sdr_core.core.queue import build_queue
from sdr_core.core.report import report, report_text

UNSEEN = dict(rooms="unclear")
PHOTOS = rules(lambda d: d["first_contact"].update(search_first=["rooms"]))
REASON = "The site says it is closed until spring."


def dossier(**extra):
    return dict(research=encode(research()), choices=dict(CHOICES)) | extra


def text(flow, when):
    data = report(flow.crm, flow.crm.operations.profile, local(when))
    json.dumps(data)
    return data.get("goodWithoutFirstContact"), report_text(data, fresh=True)


def test_photos_nobody_saw_get_one_more_look_and_then_a_pause():
    flow = configured(PHOTOS)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **UNSEEN)
    data = queue(flow, "2027-02-02 10:00")
    assert [(r["prospectId"], r["missing"]) for r in data["toResearch"]] == [(pid, ["rooms"])]
    assert data["newContacts"] == []  # The first contact still needs photos that were seen.
    study(flow, pid, "2027-02-02 10:05", **UNSEEN)
    data = queue(flow, "2027-02-03 10:00")
    assert data["toResearch"] == [] and data["stopped"]["firstContact"] == {"parked": 1}


def test_photos_seen_at_the_second_look_open_the_first_contact():
    flow = configured(PHOTOS)
    pid = flow.prospect(BUYER)
    study(flow, pid, START, **UNSEEN)
    study(flow, pid, "2027-02-02 10:05")
    flow.sync("2027-02-02 10:05")
    assert [r["prospectId"] for r in queue(flow, "2027-02-02 10:05")["newContacts"]] == [pid]


def test_a_dossier_can_carry_the_reason_to_wait():
    flow = configured()
    pid = flow.prospect(BUYER)
    result = flow.run("record_dossier", dossier(prospectId=pid, parkReason=REASON), START)
    assert result["parkedUntil"] == "2027-03-03"
    assert flow.crm.prospects[pid].dossier and flow.crm.parked[pid].reason == REASON
    data = queue(flow, START)
    assert data["newContacts"] == [] and data["stopped"]["firstContact"] == {"parked": 1}
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize("reason", [" ", "x" * 501])
def test_a_pause_without_a_usable_reason_saves_nothing(reason):
    flow = configured()
    pid = flow.prospect(BUYER)
    with pytest.raises(CommandRejected, match="reason"):
        flow.run("record_dossier", dossier(prospectId=pid, parkReason=reason), START)
    assert not flow.crm.prospects[pid].dossier and not flow.crm.parked


def test_a_started_sequence_is_parked_without_a_dossier():
    """The dossier would lift the hold, so the step would leave when the pause ends."""
    flow = begun()
    with pytest.raises(CommandRejected, match="before the first contact"):
        flow.run("record_dossier", dossier(prospectId=flow.buyer, parkReason=REASON), DUE)
    assert not flow.crm.parked


@pytest.mark.parametrize("uncertain", [False, True])
def test_a_first_contact_in_flight_is_parked_without_a_dossier(uncertain):
    flow = configured()
    pid = flow.prospect(BUYER)
    study(flow, pid, START)
    flow.sync(START)
    flow.prepare("first", pid, BUYER, 1, START)
    assert flow.reserve("first", START)["status"] == "sending"
    if uncertain:
        assert flow.outcome("first", "unknown", START)["status"] == "unknown"
    with pytest.raises(CommandRejected, match="before the first contact"):
        flow.run("record_dossier", dossier(prospectId=pid, parkReason=REASON), START)
    assert pid not in flow.crm.parked
    assert queue(flow, START)["goodWithoutFirstContact"] == {"in_flight": 1}


def test_a_referred_sequence_takes_no_pause_and_stays_ended():
    flow = started()
    automatic(flow, when="2027-02-05 09:00")
    accepted(referred(flow))
    with pytest.raises(CommandRejected, match="before the first contact"):
        flow.run("record_dossier", dossier(prospectId=flow.buyer, parkReason=REASON), DUE)
    assert not flow.crm.parked
    ended(flow)
    assert queue(flow, DUE)["goodWithoutFirstContact"] == {}


def test_a_dossier_never_shortens_a_longer_pause():
    flow = configured()
    pid = flow.prospect(BUYER)
    flow.run("park", dict(prospectId=pid, reason="Closed", until="2027-12-01"), START)
    result = flow.run("record_dossier", dossier(prospectId=pid, parkReason=REASON), START)
    assert result["parkedUntil"] == "2027-12-01" and flow.crm.parked[pid].reason == "Closed"


def waiting_for(occasion, **rule):
    """A dossier that waits for a dated occasion and carries a verified reason to wait."""
    flow = configured(rules(lambda d: d.update(occasion=OCCASION | rule)))
    pid = flow.prospect(BUYER)
    choices = dict(CHOICES, timing="later")
    payload = dossier(prospectId=pid, choices=choices, occasionDate=day(occasion))
    return flow, pid, payload | dict(parkReason=REASON)


def test_a_pause_with_its_dossier_ends_when_the_occasion_window_opens():
    flow, pid, payload = waiting_for(20, window_days=10)
    assert flow.run("record_dossier", payload, START)["parkedUntil"] == day(10)
    data = queue(flow, at(9))
    assert data["toResearch"] == [] and data["goodWithoutFirstContact"] == {"parked": 1}
    data = queue(flow, at(10))
    assert [(r["prospectId"], r["resume"]) for r in data["toResearch"]] == [(pid, "occasion_near")]
    assert data["goodWithoutFirstContact"] == {"occasion_near": 1}


def test_a_distant_occasion_keeps_the_thirty_days_and_its_day():
    flow, pid, payload = waiting_for(200)
    assert flow.run("record_dossier", payload, START)["parkedUntil"] == day(30)
    assert flow.crm.prospects[pid].dossier.occasion_date.isoformat() == day(200)
    assert queue(flow, at(29))["goodWithoutFirstContact"] == {"parked": 1}
    data = queue(flow, at(30))  # The pause ends with the dossier: a plain new study.
    assert [r["prospectId"] for r in data["toResearch"]] == [pid]
    assert "resume" not in data["toResearch"][0] and data["goodWithoutFirstContact"] == {}
    assert flow.crm == rebuild(flow.ledger.values())


def test_a_company_back_for_its_occasion_is_counted_under_that_reason():
    flow, _ = flow_with((START, later(100)))
    assert queue(flow, at(9))["goodWithoutFirstContact"] == {"monitor": 1}
    assert queue(flow, at(10))["goodWithoutFirstContact"] == {"occasion_near": 1}


def test_the_occasion_never_shortens_a_pause_someone_chose():
    flow, pid, payload = waiting_for(20, window_days=10)
    flow.run("park", dict(prospectId=pid, reason="Closed", until=day(60)), START)
    assert flow.run("record_dossier", payload, START)["parkedUntil"] == day(60)
    assert queue(flow, at(10))["toResearch"] == []


def test_the_report_line_stays_with_the_daily_numbers_when_owner_notes_are_listed():
    flow = configured()
    study(flow, flow.prospect(BUYER), START, timing="unknown")
    data = report(flow.crm, flow.crm.operations.profile, local(START))
    data["ownerNotes"] = dict(unread=1, oldest="2027-02-01", toConfirm=[])
    lines = report_text(data, fresh=True).splitlines()
    market = next(n for n, line in enumerate(lines) if line.startswith("Prospecting by market"))
    assert lines[market + 1] == "A or B without a first contact: 1 (monitor: 1)"


def test_a_deal_is_left_out_and_an_unverified_mailbox_is_a_new_study():
    flow = configured()
    deal, generic = flow.prospect("b@deal.example"), flow.prospect("b@generic.example")
    study(flow, deal, START)
    study(flow, generic, START, access="generic")
    calendar = flow.crm.operations.profile.calendar
    opened = Deal.inbound(MessageId("m"), local(START), calendar)
    crm = replace(flow.crm, deals={deal: opened})
    view = build_queue(crm, crm.operations, local(START)).as_json()
    assert view["stopped"]["firstContact"] == {"deal": 1}
    assert view["goodWithoutFirstContact"] == {"new_study": 1}


def test_the_research_model_saves_a_dossier_and_its_pause_in_one_answer(tmp_path):
    flow = configured()
    pid = flow.prospect(BUYER)
    now = local("2027-02-01 10:10")
    service, _ = setup(tmp_path, now=now)
    for revision, entry in enumerate(flow.ledger.values()):
        service.store.execute(revision, entry.command)
    (tmp_path / "active").touch()
    (tmp_path / "quota.json").write_text('{"enabled":true}')
    publish(tmp_path, sample(now=now))
    runtime = answer({pid: {"type": "record_dossier", "payload": dossier(parkReason=REASON)}})
    assert service.cycle(runtime).status == "completed"
    ((prompt, *_),) = runtime.calls
    assert "parkReason" in prompt and "Never use it on a row with hold" in prompt
    crm = service.store.read().crm
    assert crm.prospects[pid].dossier and crm.parked[pid].reason == REASON
    view = host_queue(service)
    assert view["toResearch"] == [] and view["newContacts"] == []


def test_the_report_says_why_good_accounts_have_no_first_contact():
    flow = configured(PHOTOS)
    names = ("ready", "look", "wait", "later", "parked", "weak", "new", "contacted")
    ids = {name: flow.prospect(f"b@{name}.example") for name in names}
    changes = {
        "look": UNSEEN,
        "wait": dict(timing="unknown"),
        "later": dict(timing="unknown"),
        "weak": dict(need="covered"),
    }
    for name in names[:6]:
        study(flow, ids[name], START, **changes.get(name, {}))
    flow.run("park", dict(prospectId=ids["parked"], reason="Closed"), START)
    flow.send("first", ids["contacted"], "b@contacted.example", 1, START)
    counts, page = text(flow, START)
    assert counts == {"monitor": 2, "parked": 1, "search": 1}
    line = "A or B without a first contact: 4 (monitor: 2, parked: 1, search: 1)"
    assert line in page.splitlines()
    assert queue(flow, START)["goodWithoutFirstContact"] == counts
    # A dossier too old to use is new research, not a good account that waits.
    counts, page = text(flow, "2027-03-05 10:00")
    assert counts == {} and "A or B without a first contact: 0" in page.splitlines()


def test_a_report_without_an_adopted_profile_has_no_such_line():
    data = report(CrmState(), PHOTOS.profile, local(START))
    assert "goodWithoutFirstContact" not in data
    assert "without a first contact" not in report_text(data, fresh=True)
