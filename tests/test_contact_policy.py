import pytest
from test_qualification import STRICT, begun, configured, queue, study
from test_sequence import BUYER
from test_sequence_integration import DUE, START, ingest

from sdr_core.core.commands import CommandRejected, rebuild
from sdr_core.core.contact_policy import reserved_mailbox
from sdr_core.core.experiments import results
from sdr_core.core.sequence import sequence_of


def test_access_orders_eligible_contacts_and_records_the_observed_group():
    flow = configured()
    generic = flow.prospect("info@bistro.example")
    buyer = flow.prospect(BUYER)
    study(flow, generic, START, access="generic", budget="documented")
    study(flow, buyer, START, need="partial")
    flow.sync(START)
    data = queue(flow, START)
    assert data["toResearch"] == []
    assert [(r["prospectId"], r["score"]) for r in data["newContacts"]] == [
        (buyer, 8),
        (generic, 10),
    ]
    flow.send("one", generic, "info@bistro.example", 1, START)
    flow.send("two", buyer, BUYER, 1, "2027-02-01 10:10")
    study(flow, generic, DUE)
    ingest(flow, "no", BUYER, "Grazie, non siamo interessati.")
    groups = results(flow.crm)["labels"]["access"]
    assert groups["generic"]["sent"] == groups["decision_maker"]["sent"] == 1
    assert groups["decision_maker"]["negative"] == 1
    assert groups["generic"]["negative"] == 0
    assert rebuild(flow.ledger.values()) == flow.crm
    assert "access" not in results(begun(STRICT).crm)["labels"]


@pytest.mark.parametrize(
    "name",
    [
        "news.press",
        "team+reservations",
        "hotel_prenota",
        "office-helpdesk",
        "No-Reply",
        "uk.customer.service",
    ],
)
def test_reserved_roles_stop_at_queue_and_prepare(name):
    flow = configured()
    to = name.lower() + "@hall.example"
    pid = flow.prospect(to)
    study(flow, pid, START)
    flow.sync(START)
    assert queue(flow, START)["stopped"]["firstContact"] == {"reserved_mailbox": 1}
    with pytest.raises(CommandRejected, match="reserved mailbox"):
        flow.prepare("one", pid, to, 1, START)
    assert not reserved_mailbox("impression@support.example")


def test_decline_stops_a_second_mailbox_even_after_preparation():
    flow = configured()
    other = "info@acme.example"
    pid = flow.prospect(other)
    flow.prepare("one", pid, other, 1, START)
    flow.sync(START)
    flow.run(
        "suppress_recipient", dict(address=BUYER, reason="refusal", evidence="Declined"), START
    )
    assert queue(flow, START)["stopped"]["firstContact"] == {"company_declined": 1}
    with pytest.raises(CommandRejected, match="declined"):
        flow.reserve("one", START)


def test_skip_is_local_replayable_and_keeps_the_gap_after_a_late_send():
    flow = begun()
    flow.prepare("two", flow.buyer, BUYER, 2, DUE)
    payload = dict(prospectId=flow.buyer, email=BUYER, reason="Waiting for a product update")
    result = flow.run("skip_follow_up", payload, "2027-02-05 23:59", "skip")
    assert result["until"] == "2027-02-06"
    assert flow.run("skip_follow_up", payload, "2027-02-06 00:01", "skip") == result
    assert flow.crm.follow_up_skips[BUYER].reason == payload["reason"]
    data = queue(flow, "2027-02-05 23:59")
    assert data["deferred"]["followUp"]["counts"] == {"skipped": 1}
    with pytest.raises(CommandRejected, match="skipped"):
        flow.reserve("two", "2027-02-05 23:59")
    with pytest.raises(CommandRejected, match="skipped"):
        flow.prepare("other", flow.buyer, BUYER, 2, "2027-02-05 23:59")
    later = "2027-02-08 10:00"
    flow.sync(later)
    assert queue(flow, later)["followUps"][0]["preparedId"] == "two"
    flow.send("two", flow.buyer, BUYER, 2, later)
    assert sequence_of(flow.crm, BUYER).next_due.isoformat() == "2027-02-15"
    assert flow.crm == rebuild(flow.ledger.values())


def test_skip_cannot_override_a_stop_or_move_a_future_step():
    flow = begun()
    payload = dict(prospectId=flow.buyer, email=BUYER, reason="Check tomorrow")
    with pytest.raises(CommandRejected, match="due"):
        flow.run("skip_follow_up", payload, START)
    with pytest.raises(CommandRejected, match="reason"):
        flow.run("skip_follow_up", payload | {"reason": " "}, DUE)
    flow.run("suppress_recipient", dict(address=BUYER, reason="opt_out", evidence="Stop"), DUE)
    with pytest.raises(CommandRejected):
        flow.run("skip_follow_up", payload, DUE)
    assert not flow.crm.follow_up_skips
    assert BUYER in flow.crm.suppressions


def test_an_unrelated_page_cannot_substantiate_a_generic_address():
    flow = configured()
    pid = flow.prospect(BUYER)
    study(flow, pid, START, access="generic")
    flow.sync(START)
    data = queue(flow, START)
    assert not data["newContacts"]
    assert [r["prospectId"] for r in data["toResearch"]] == [pid]
    with pytest.raises(CommandRejected, match="published mailbox"):
        flow.prepare("one", pid, BUYER, 1, START)


@pytest.mark.parametrize("command", ["skip-follow-up", "close-sequence"])
def test_sequence_cli_replays_without_a_second_write(tmp_path, monkeypatch, capsys, command):
    import json

    from test_sequence import EXAMPLE, local

    from sdr_core.cli import main
    from sdr_core.core.store import Store

    flow = begun()
    store = Store(tmp_path)
    for revision, entry in enumerate(flow.ledger.values()):
        store.execute(revision, entry.command)

    class Due:
        @staticmethod
        def now(tz):
            return local(DUE).astimezone(tz)

    monkeypatch.setattr("sdr_core.operations_cli.datetime", Due)
    payload = dict(prospectId=flow.buyer, email=BUYER, reason="Check inventory")
    args = [
        command,
        "--data-dir",
        str(tmp_path),
        "--profile",
        str(EXAMPLE),
        "--command-id",
        "skip",
        "--payload",
        json.dumps(payload),
    ]
    for replayed in (False, True):
        assert main(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["replayed"] is replayed
        assert result["revision"] == len(flow.ledger) + 1
    snapshot = store.read()
    assert rebuild(snapshot.ledger.values()) == snapshot.crm


def test_a_later_opt_out_survives_the_skip_expiry():
    flow = begun()
    payload = dict(prospectId=flow.buyer, email=BUYER, reason="Check inventory")
    flow.run("skip_follow_up", payload, DUE)
    ingest(flow, "stop", body="Please unsubscribe.", when="2027-02-05 11:00")
    later = "2027-02-08 10:00"
    flow.sync(later)
    assert not queue(flow, later)["followUps"]
    with pytest.raises(CommandRejected, match="suppressed"):
        flow.prepare("two", flow.buyer, BUYER, 2, later)


def test_access_label_cannot_keep_a_closed_trial_alive():
    from test_experiments import SPEC
    from test_sequence import local

    from sdr_core.core.codec import encode

    flow = configured()
    to = "info@bistro.example"
    pid = flow.prospect(to)
    study(flow, pid, START, access="generic")
    flow.run("declare_experiment", encode(SPEC), START)
    before, end = "2027-03-01 09:59", "2027-03-01 10:00"
    flow.sync(before)
    flow.prepare("old", pid, to, 1, before)
    assert flow.crm.outbox["old"].arms == {"trial": "fact"}
    assert queue(flow, before)["newContacts"][0]["preparedId"] == "old"
    row = queue(flow, end)["newContacts"][0]
    assert not row["arms"] and row["preparedId"] is None
    with pytest.raises(CommandRejected, match="experiment"):
        flow.reserve("old", end)
    flow.send("new", pid, to, 1, end)
    assert flow.crm.outbox["new"].arms == {}
    assert "access" not in results(flow.crm, local(before))["labels"]
    report = results(flow.crm, local(end))
    assert report["labels"]["access"]["generic"]["sent"] == 1
    assert not report["experiments"][0]["active"]
    assert rebuild(flow.ledger.values()) == flow.crm
