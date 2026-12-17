"""An open reply, a possible reply or an unconfirmed answer holds its own prospect, nobody else."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_delivery_cycle import setup
from test_prospect_source import execute
from test_queue import snapshot
from test_research_batches import CLASSIFY, NOW, add, answer, host  # noqa: F401
from test_sequence import AGENT, BUYER, POLICY, RULES, Flow, local, rules_for
from test_sequence_integration import DUE, START, ingest

from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.core.model import CrmState
from sdr_core.core.queue import build_queue
from sdr_core.core.report import anonymous_metrics, report
from sdr_core.core.store import Store
from sdr_core.delivery import demo
from sdr_core.lanes.queue import Lane

OTHER = "front@other.test"
SECOND = "events@acme.example"
COLLEAGUE = "someone@acme.example"


def two_due():
    """Two prospects with step 2 due. The first one has a second contact."""
    flow = Flow()
    flow.buyer, flow.other = flow.prospect(BUYER), flow.prospect(OTHER)
    contacts(flow, BUYER, SECOND)
    flow.send("first", flow.buyer, BUYER, 1, START)
    flow.send("far", flow.other, OTHER, 1, START)
    return flow


def contacts(flow, *addresses):
    flow.run(
        "edit_prospect",
        dict(
            prospectId=flow.buyer,
            name="Acme",
            country="IT",
            segment="restaurants",
            contacts=[{"email": a} for a in addresses],
        ),
        START,
    )


def writes(flow, sender, key="mail", **changes):
    """A message outside every known thread."""
    return ingest(flow, key, sender, **{"inReplyTo": None, "subject": "Dinner"} | changes)


def offered(flow, when=DUE):
    data = snapshot(flow, when).as_json()
    return {row["prospectId"] for row in data["followUps"] + data["newContacts"]}


@pytest.mark.parametrize(
    ("sender", "change", "category"),
    [
        (SECOND, {}, "needs_review"),
        (SECOND, {"subject": "Invoice"}, "admin"),
        (SECOND, {"subject": "Our newsletter"}, "non_commercial"),
        (COLLEAGUE, {}, "needs_review"),
        ("chef@kitchen.acme.example", {}, "needs_review"),
    ],
)
def test_open_message_holds_every_contact_of_its_prospect_only(sender, change, category):
    flow = two_due()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    assert writes(flow, sender, **change)["category"] == category
    flow.sync(DUE)
    assert offered(flow) == {flow.other}
    (row,) = snapshot(flow, DUE).as_json()["replies"]
    assert row["holds"] == [flow.buyer]
    with pytest.raises(CommandRejected):
        flow.reserve("second", DUE)
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    flow.prepare("elsewhere", flow.other, OTHER, 2, DUE)
    assert flow.reserve("elsewhere", DUE)["status"] == "sending"
    flow.run("resolve_non_commercial", dict(messageId="mail", evidence="Spam"), DUE)
    flow.prepare("retry", flow.buyer, BUYER, 2, DUE)
    assert flow.reserve("retry", DUE)["status"] == "sending"
    assert flow.crm == rebuild(flow.ledger.values())


def test_prepared_step_is_refused_at_reserve_by_a_possible_reply():
    flow = two_due()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(DUE)
    writes(flow, COLLEAGUE)
    assert flow.crm.outbox["second"].status == "ready"
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.reserve("second", DUE)


def test_human_reply_without_a_deal_still_holds():
    flow = two_due()
    reply = writes(flow, SECOND, to=["alias@list.test"], inReplyTo="unknown")
    assert reply["category"] == "reply" and flow.buyer not in flow.crm.deals
    flow.sync(DUE)
    assert offered(flow) == {flow.other}
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)


def test_unlinked_reply_can_be_dismissed_but_a_linked_one_cannot():
    flow = two_due()
    assert writes(flow, COLLEAGUE, inReplyTo="unknown")["category"] == "reply"
    flow.sync(DUE)
    assert offered(flow) == {flow.other}
    flow.run("resolve_non_commercial", dict(messageId="mail", evidence="Supplier"), DUE)
    assert offered(flow) == {flow.buyer, flow.other}
    writes(flow, SECOND, "linked", inReplyTo="unknown")
    with pytest.raises(CommandRejected):
        flow.run("resolve_non_commercial", dict(messageId="linked", evidence="Supplier"), DUE)


def test_unrelated_mail_holds_nobody():
    flow = two_due()
    writes(flow, "someone@elsewhere.test")
    writes(flow, COLLEAGUE, "news", subject="Our newsletter")
    flow.sync(DUE)
    assert offered(flow) == {flow.buyer, flow.other}


@pytest.mark.parametrize("listed", [True, False])
def test_webmail_domain_is_not_a_company(listed):
    policy = replace(POLICY, shared_domains=("webmail.test",) if listed else ())
    flow = Flow(policy)
    prospects = {flow.prospect(f"{name}@webmail.test") for name in (("a",) if listed else "ab")}
    for pid in prospects:
        flow.send(f"to-{pid}", pid, flow.crm.prospects[pid].contacts[0].email, 1, START)
    writes(flow, "stranger@webmail.test")
    flow.sync(DUE)
    rows = build_queue(flow.crm, rules_for(policy), local(DUE)).as_json()["followUps"]
    assert {row["prospectId"] for row in rows} == prospects


def website(flow, pid, email, site):
    flow.run(
        "edit_prospect",
        dict(
            prospectId=pid,
            name="Acme",
            country="IT",
            segment="restaurants",
            website=site,
            contacts=[{"email": email}],
        ),
        START,
    )


@pytest.mark.parametrize("listed", [(), ("webmail.test",), ("webmail.test", "pages.example")])
def test_platform_mail_holds_nobody(listed):
    policy = replace(POLICY, shared_domains=listed)
    flow = Flow(policy)
    prospects = set()
    for name in "ab":
        email = f"{name}@webmail.test"
        pid = flow.prospect(email)
        website(flow, pid, email, f"https://www.pages.example/{name}")
        flow.send(f"to-{name}", pid, email, 1, START)
        prospects.add(pid)
    writes(flow, "no-reply@mail.pages.example")
    flow.sync(DUE)
    rows = build_queue(flow.crm, rules_for(policy), local(DUE)).as_json()["followUps"]
    assert {row["prospectId"] for row in rows} == prospects


@pytest.mark.parametrize(
    ("email", "site"),
    [("info@acme-group.test", "https://www.acme.test"), ("info@events.acme.test", None)],
)
def test_company_is_matched_by_any_website_and_by_a_parent_domain(email, site):
    flow = Flow()
    pid = flow.prospect(email)
    website(flow, pid, email, site)
    flow.send("first", pid, email, 1, START)
    flow.sync(DUE)
    assert offered(flow) == {pid}
    writes(flow, "chef@acme.test")
    assert not offered(flow)
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("second", pid, email, 2, DUE)


def test_venues_that_share_a_company_website_are_all_held():
    flow = Flow()
    for email in (BUYER, SECOND):
        pid = flow.prospect(email)
        website(flow, pid, email, "https://acme.example")
        flow.send(f"to-{email}", pid, email, 1, START)
    flow.sync(DUE)
    assert len(offered(flow)) == 2
    writes(flow, COLLEAGUE)
    assert not offered(flow)


def test_new_prospect_on_the_domain_does_not_release_the_hold():
    flow = two_due()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(DUE)
    writes(flow, COLLEAGUE)
    flow.prospect("hotel@acme.example", DUE)
    assert flow.buyer not in offered(flow)
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.reserve("second", DUE)


def test_company_mail_holds_despite_a_wrong_date():
    flow = two_due()
    early = (local(START) - timedelta(minutes=1)).isoformat()
    writes(flow, COLLEAGUE, at=early)
    flow.sync(DUE)
    assert offered(flow) == {flow.other}


def test_old_company_mail_found_late_holds_nobody():
    flow = two_due()
    writes(flow, COLLEAGUE, at=(local(START) - timedelta(days=300)).isoformat())
    flow.sync(DUE)
    assert offered(flow) == {flow.buyer, flow.other}


def test_reply_written_during_the_scan_still_holds():
    flow = two_due()
    scan = local(START) - timedelta(minutes=1)
    written = (local(START) + timedelta(minutes=1)).isoformat()
    writes(flow, COLLEAGUE, when=scan.isoformat(), at=written)
    flow.sync(DUE)
    assert offered(flow) == {flow.other}


@pytest.mark.parametrize("year", ["0001-01-01", "9999-12-31"])
def test_extreme_mail_dates_stop_nothing(year):
    flow = two_due()
    writes(flow, "promo@nobody.test", at=f"{year}T23:59:59+00:00")
    flow.sync(DUE)
    assert offered(flow) == {flow.buyer, flow.other}


@pytest.mark.parametrize(
    "at",
    [
        "0001-01-01T00:00:00+14:00",
        "0001-01-01T00:00:00+00:00",
        "9999-12-31T23:59:59+00:00",
        "9999-12-31T23:59:59-12:00",
    ],
)
@pytest.mark.parametrize(
    "mail",
    [
        dict(sender="promo@nobody.test"),
        dict(sender=BUYER, inReplyTo="first"),
        dict(sender=BUYER, body="unsubscribe"),
        dict(sender=BUYER, headers={"Auto-Submitted": "auto-replied"}),
        dict(sender=RULES.profile.mailboxes.owner, to=[BUYER]),
        dict(sender=BUYER, to=[RULES.profile.mailboxes.owner], inReplyTo="first"),
        dict(sender=RULES.profile.mailboxes.send, to=[BUYER], direction="outbound"),
    ],
    ids=["stranger", "reply", "opt-out", "automatic", "owner", "to owner", "our own"],
)
def test_mail_dates_near_the_calendar_limits_are_handled(at, mail):
    flow = two_due()
    writes(flow, **mail, at=at)
    writes(flow, **mail, key="again", at=at)
    flow.sync(DUE)
    assert flow.other in offered(flow)
    assert report(flow.crm, RULES.profile, local(DUE))["date"] == "2027-02-05"
    anonymous_metrics(flow.crm, local(DUE))
    assert flow.crm == rebuild(flow.ledger.values())
    assert flow.crm == decode(CrmState, encode(flow.crm))


@pytest.mark.parametrize("ahead", [timedelta(0), timedelta(hours=2), timedelta(days=365)])
def test_first_contact_after_the_message_does_not_release_the_hold(ahead):
    flow = Flow()
    pid = flow.prospect("info@acme.test")
    flow.send("first", pid, "info@acme.test", 1, START)
    scan = local(START) + timedelta(hours=1)
    writes(flow, "chef@acme.test", when=scan.isoformat(), at=(scan + ahead).isoformat())
    sales = flow.prospect("sales@acme.test", scan.isoformat())
    later = (scan + timedelta(hours=1)).isoformat()
    flow.send("second", sales, "sales@acme.test", 1, later, body=STAGE)
    flow.sync(DUE)
    assert pid not in offered(flow)
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("next", pid, "info@acme.test", 2, DUE)


def related(*rows):
    flow = Flow()
    bodies = (STAGE, "Glass walls near the kitchen ring loudly. Could we sketch some panels?")
    for (email, site), body in zip(rows, bodies, strict=True):
        pid = flow.prospect(email)
        website(flow, pid, email, site)
        flow.send(f"to-{email}", pid, email, 1, START, body=body)
    flow.sync(DUE)
    assert len(offered(flow)) == len(rows)
    return flow


@pytest.mark.parametrize("sender", ["chef@acme.test", "chef@events.acme.test"])
def test_related_domains_do_not_cancel_each_other(sender):
    flow = related(("info@acme.test", None), ("info@events.acme.test", None))
    writes(flow, sender)
    assert not offered(flow)


def test_parent_domain_of_many_confirmed_sites_holds_nobody():
    names = [f"{name}.hosting.example" for name in ("one", "two")]
    flow = related(*((f"info@{name}", f"https://{name}") for name in names))
    writes(flow, "no-reply@hosting.example")
    assert len(offered(flow)) == 2
    writes(flow, f"chef@{names[0]}", "second")
    assert len(offered(flow)) == 1


def test_waiting_prospect_is_not_a_historical_follow_up():
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    contacts(flow, BUYER, SECOND)
    ingest(
        flow, "old", AGENT, when=START, direction="outbound", to=[BUYER],
        threadId="TH", inReplyTo=None,
    )  # fmt: skip
    flow.sync(DUE)
    assert snapshot(flow, DUE).as_json()["historicalFollowUps"]
    writes(flow, SECOND)
    assert not snapshot(flow, DUE).as_json()["historicalFollowUps"]


def test_never_contacted_prospect_is_held_by_its_own_address_not_by_its_domain():
    for sender, held in ((BUYER, True), (COLLEAGUE, False)):
        flow = Flow()
        writes(flow, sender, when="2027-01-04 08:00")
        pid = flow.prospect(BUYER)
        flow.research(pid, START)
        flow.sync(START)
        assert (pid not in offered(flow, START)) == held
        if held:
            with pytest.raises(CommandRejected, match="waits for our reply"):
                flow.prepare("new", pid, BUYER, 1, START)
        else:
            flow.prepare("new", pid, BUYER, 1, START)


@pytest.mark.parametrize("status", ["sending", "unknown"])
def test_unconfirmed_answer_holds_its_prospect(status):
    flow = two_due()
    ingest(flow, "human", SECOND, threadId="T-second")
    flow.sync(DUE)
    flow.run(
        "prepare_reply",
        dict(outreachId="a", prospectId=flow.buyer, messageId="human", to=SECOND, body="Sure."),
        DUE,
    )
    flow.reserve("a", DUE)
    if status == "unknown":
        flow.outcome("a", "unknown", DUE)
    # Even with no deal and no message left, the unconfirmed answer is enough.
    flow.crm = replace(flow.crm, deals={}, messages={}, classifications={})
    assert offered(flow) == {flow.other}
    with pytest.raises(CommandRejected, match="waits for our reply"):
        flow.prepare("retry", flow.buyer, BUYER, 2, DUE)


def test_hold_frees_no_extra_slot():
    flow = two_due()
    before = snapshot(flow, DUE)
    writes(flow, COLLEAGUE)
    after = snapshot(flow, DUE)
    assert (before.sendable_now, before.details["cap"]) == (
        after.sendable_now,
        after.details["cap"],
    )


STAGE = "Your bar sits next to the stage. Would a plan for calmer evenings help?"


def copy(body):
    draft = json.loads(demo.offline().result.stdout)
    draft["payload"]["body"] = body
    return FakeRuntime(RunResult(0, json.dumps(draft)))


def delivery(tmp_path, *prospects):
    """Pat was contacted and has answered. Nobody prepared our answer."""
    store = Store(tmp_path)
    demo.seed(store, RULES)
    (tmp_path / "active").touch()
    service, box = setup(tmp_path)
    assert service.cycle(demo.offline()).status == "completed"
    later = demo.NOW + timedelta(days=1)
    service.clock = box._clock = lambda: later
    for number, email in enumerate(prospects):
        pid = execute(
            store,
            "add_prospect",
            later,
            name=f"Other {number}",
            country="IT",
            segment="restaurants",
            contacts=[dict(email=email)],
        ).result["prospectId"]
        dossier = next(
            e.command for e in store.read().ledger.values() if e.command.type == "record_dossier"
        )
        execute(store, "record_dossier", later, **{**dossier.payload, "prospectId": pid})
    box.deliver(
        service.mail.sender,
        "INBOX",
        message_id="<reply@glass-bay.example>",
        sender=(box.sent[0].to,),
        to=(service.mail.sender,),
        date=later,
        in_reply_to=box.sent[0].message_id,
        body="Can you tell us more?",
        subject="Dining room",
    )
    return service, box


def test_stalled_reply_lets_the_next_lane_dispatch(tmp_path):
    service, box = delivery(tmp_path, OTHER)
    pat = box.sent[0].to
    for _ in range(3):
        outcome = service.cycle(copy(STAGE))
        assert (outcome.lane, outcome.status) == (Lane.REPLIES, "blocked")
    outcome = service.cycle(copy(STAGE))
    assert (outcome.lane, outcome.status) == (Lane.OUTREACH, "completed")
    assert [m.to for m in box.sent] == [pat, OTHER]
    for _ in range(4):
        service.cycle(copy(STAGE))
    assert [m.to for m in box.sent] == [pat, OTHER]


def test_two_stalled_lanes_leave_the_third_running(tmp_path):
    service, box = delivery(tmp_path, OTHER)
    silent = FakeRuntime(RunResult(0, "BLOCKED: no draft"))
    lanes = [service.cycle(silent).lane for _ in range(7)]
    assert lanes == [Lane.REPLIES] * 3 + [Lane.OUTREACH] * 3 + [Lane.RESEARCH]
    assert len(box.sent) == 1


def test_manual_dispatch_passes_another_prospects_reply_but_never_its_own(tmp_path):
    service, box = delivery(tmp_path, OTHER)
    service.sync()
    store = service.store
    payload = json.loads(demo.offline().result.stdout)["payload"]
    payload["body"] = STAGE
    pid = next(p.id for p in store.read().crm.prospects.values() if p.contacts[0].email == OTHER)
    execute(
        store, "prepare_step", service.clock(), **payload, outreachId="b", prospectId=pid,
        to=OTHER, step=1,
    )  # fmt: skip
    box.deliver(
        service.mail.sender,
        "INBOX",
        message_id="<late@other.test>",
        sender=(OTHER,),
        to=(service.mail.sender,),
        date=service.clock(),
        body="Who are you?",
        subject="Hello",
    )
    with pytest.raises(CommandRejected):
        service.dispatch("b")
    execute(
        store,
        "resolve_non_commercial",
        service.clock(),
        messageId=next(m.id for m in store.read().crm.messages.values() if m.sender == OTHER),
        evidence="Wrong address",
    )
    execute(
        store, "prepare_step", service.clock(), **payload, outreachId="c", prospectId=pid,
        to=OTHER, step=1,
    )  # fmt: skip
    assert service.dispatch("c") == "sent"
    assert [m.to for m in box.sent][1:] == [OTHER]


def inbound(store, sender, key="mail"):
    return execute(
        store,
        "ingest_message",
        NOW,
        id=key,
        sender=sender,
        direction="inbound",
        to=[AGENT],
        subject="Hello",
        body="A question",
        at=NOW.isoformat(),
    )


def mailbox(service, pid):
    return service.store.read().crm.prospects[pid].contacts[0].email


def stall_replies(service):
    runtime = FakeRuntime()
    for _ in range(3):
        assert service.cycle(runtime).lane == Lane.REPLIES
    assert not runtime.calls


def test_research_continues_for_other_prospects(host):  # noqa: F811
    waiting, free = add(host), add(host, 2)
    inbound(host.store, mailbox(host, waiting))
    stall_replies(host)
    runtime = answer({free: CLASSIFY})
    assert host.cycle(runtime).status == "completed"
    assert waiting not in runtime.calls[0][0]
    assert host.store.read().crm.prospects[free].segment == "restaurants"


def test_reply_during_the_batch_drops_only_its_row(host):  # noqa: F811
    rows = [add(host, n) for n in range(3)]
    late = min(rows)
    runtime = answer({pid: CLASSIFY for pid in sorted(rows)})
    run = runtime.run

    def intervene(*args):
        inbound(host.store, mailbox(host, late))
        return run(*args)

    runtime.run = intervene
    assert host.cycle(runtime).status == "completed"
    crm = host.store.read().crm
    assert {pid for pid in rows if crm.prospects[pid].segment} == set(rows) - {late}


def test_uncertain_send_keeps_only_its_prospect_out_of_research():
    flow = Flow()
    flow.buyer = flow.prospect(BUYER)
    contacts(flow, BUYER, SECOND)
    flow.prepare("one", flow.buyer, SECOND, 1, START)
    flow.sync(START)
    flow.reserve("one", START)
    flow.outcome("one", "unknown", START)
    fresh = flow.prospect(OTHER)
    later = (local(START) + RULES.dossier.max_age + timedelta(days=1)).isoformat()
    flow.sync(later)
    assert snapshot(flow, later).to_research == (fresh,)


def test_uncertain_send_does_not_stop_research(tmp_path, monkeypatch, host):  # noqa: F811
    pid = add(host)
    queue = host._lane_queue

    def uncertain(*args):
        return replace(queue(*args), uncertain=("other",))

    monkeypatch.setattr(host, "_lane_queue", uncertain)
    assert host.cycle(answer({pid: CLASSIFY})).status == "completed"
