import json
import shutil
from datetime import timedelta

import pytest
from test_sequence import EXAMPLE

from sdr_core.adapters.mail.base import MailError
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.runtime.base import FailureClass, RunResult
from sdr_core.adapters.runtime.fake import FakeRuntime
from sdr_core.core.model import CommandRejected
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import Store
from sdr_core.delivery import alert, demo
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.cycle import Delivery
from sdr_core.lanes.cycle import Outcome
from sdr_core.lanes.queue import Lane
from sdr_core.profile import ProfileError, load_profile

OPS = "ops@corvino-labs.example"
CALENDAR = load_profile(EXAMPLE).calendar
# demo.NOW is 10:00 in Rome on a Monday; the send window runs 09:00 to 19:00.
NOW = demo.NOW


def profile_with(tmp_path, section):
    directory = tmp_path / "profile"
    shutil.copytree(EXAMPLE, directory)
    toml = directory / "profile.toml"
    toml.write_text(toml.read_text() + "\n" + section)
    return directory


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def later(self, minutes):
        self.now += timedelta(minutes=minutes)


def service(tmp_path, section=f'[alerts]\nchannel = "mail"\nto = "{OPS}"\n'):
    profile = profile_with(tmp_path, section) if section else EXAMPLE
    rules = OperationsProfile.load(profile)
    data = tmp_path / "data"
    store = Store(data)
    demo.seed(store, rules)
    (data / "active").touch()
    clock = Clock()
    box = FakeMailbox(clock)
    return Delivery(store, profile, MailBinding(rules.profile, box), clock), box, clock


def state(host):
    return json.loads((host.store.directory / alert.STATE).read_text())


def alerts_sent(box):
    return [m for m in box.sent if m.to == OPS]


def broken(host):
    def offline(*args):
        raise MailError("connection lost")

    host.mail.fetch = offline


def cycle(host, runtime=None):
    try:
        return host.cycle(runtime or demo.offline())
    except (MailError, Crash):
        return None


# Configuration


@pytest.mark.parametrize(
    "section, issue",
    [
        ('[alerts]\nchannel = "mail"\n', "alerts.to"),
        (f'[alerts]\nchannel = "file"\nto = "{OPS}"\n', "alerts.to"),
        ('[alerts]\nchannel = "chat"\n', "alerts.channel"),
        (f'[alerts]\nchannel = "mail"\nto = "{OPS}"\nurl = "x"\n', "alerts.url"),
        ('[alerts]\nchannel = "mail"\nto = "Info+ops@corvino-labs.example"\n', "alerts.to"),
    ],
)
def test_the_channel_and_its_recipient_come_only_from_the_profile(tmp_path, section, issue):
    with pytest.raises(ProfileError) as error:
        load_profile(profile_with(tmp_path, section))
    assert issue in {i.field for i in error.value.issues}


def test_a_profile_without_alerts_records_nothing(tmp_path):
    host, box, clock = service(tmp_path, section=None)
    broken(host)
    for _ in range(10):
        cycle(host)
        clock.later(10)
    assert not (host.store.directory / alert.STATE).exists() and not box.sent


# Counting and the alert


def test_an_hour_stopped_in_the_window_sends_one_alert_and_the_restart_says_so(tmp_path):
    host, box, clock = service(tmp_path)
    broken(host)
    for _ in range(6):
        assert cycle(host) is None
        clock.later(10)
    # 50 minutes between six stopped runs: not yet.
    assert not alerts_sent(box) and state(host)["since"] == NOW.isoformat()
    cycle(host)
    (sent,) = alerts_sent(box)
    assert sent.subject.startswith("Agent stopped [AL") and "error:MailError" in sent.body
    assert "2027-02-01 10:00" in sent.body and "60 minutes" in sent.body
    # The text names codes and times only: no mail, prospect or profile data.
    assert "@" not in sent.body and "glass-bay" not in sent.body
    for _ in range(12):
        clock.later(10)
        cycle(host)
    assert len(alerts_sent(box)) == 1

    del host.mail.fetch
    clock.later(10)
    assert cycle(host).status in ("completed", "idle", "reserved")
    restart = alerts_sent(box)[-1]
    assert restart.subject.startswith("Agent running again [AL")
    assert "stopped since 2027-02-01 10:00 (error:MailError)" in restart.body
    assert "not confirmed" not in restart.body
    assert "since" not in state(host)
    clock.later(10)
    cycle(host)
    assert len(alerts_sent(box)) == 2


def test_only_time_inside_the_window_counts():
    def run(st, at, found=alert.BLOCK):
        return alert.evaluate(st, found, "stalled", at, CALENDAR, [])

    evening = NOW.replace(hour=17, minute=30)  # 18:30 in Rome
    st = {}
    for minutes in (0, 10, 20, 29):
        st = run(st, evening + timedelta(minutes=minutes))
    st = run(st, evening + timedelta(minutes=40), alert.JUSTIFIED)  # 19:10, outside
    morning = evening + timedelta(hours=15, minutes=30)  # 09:00 the next day
    for minutes in (0, 10, 20, 30):
        st = run(st, morning + timedelta(minutes=minutes))
    assert not st["queue"] and st["counted"] == 29 * 60 + 30 * 60
    st = run(st, morning + timedelta(minutes=31))
    (message,) = st["queue"]
    assert message["kind"] == "block" and "60 minutes" in message["text"]
    assert "2027-02-01 18:30" in message["text"]


def test_a_new_day_does_not_add_the_night():
    st = alert.evaluate({}, alert.BLOCK, "stalled", NOW.replace(hour=17, minute=50), CALENDAR, [])
    st = alert.evaluate(st, alert.BLOCK, "stalled", NOW + timedelta(days=1), CALENDAR, [])
    assert st["counted"] == 0 and not st["queue"]


@pytest.mark.parametrize(
    "outcome, reason",
    [
        (Outcome("suspended"), "suspended"),
        (Outcome("paused", resume_at=NOW + timedelta(hours=3)), "paused"),
        (Outcome("failed", failure=FailureClass.USAGE_LIMIT), "usage_limit"),
    ],
)
def test_a_chosen_or_expected_stop_never_counts(tmp_path, outcome, reason):
    host, _, _ = service(tmp_path)
    crm = host.store.read().crm
    assert alert.verdict(outcome, None, crm, CALENDAR, False, NOW, False) == (
        alert.JUSTIFIED,
        reason,
    )


def test_outside_the_window_even_an_error_is_expected(tmp_path):
    host, _, _ = service(tmp_path)
    crm = host.store.read().crm
    night = NOW.replace(hour=22)
    assert alert.verdict(None, ValueError(), crm, CALENDAR, False, night, False)[0] == (
        alert.JUSTIFIED
    )


@pytest.mark.parametrize(
    "outcome, reason",
    [
        (Outcome("blocked"), "blocked"),
        (Outcome("failed", failure=FailureClass.TIMEOUT), "failed:timeout"),
        (Outcome("failed"), "failed:other"),
        (Outcome("strange"), "unknown:strange"),
    ],
)
def test_every_other_outcome_in_the_window_is_a_stop(tmp_path, outcome, reason):
    host, _, _ = service(tmp_path)
    host.sync()
    crm = host.store.read().crm
    assert alert.verdict(outcome, None, crm, CALENDAR, False, NOW, False) == (alert.BLOCK, reason)


def test_mail_left_unread_is_a_stop_even_when_the_run_found_nothing_to_do(tmp_path):
    host, _, _ = service(tmp_path)
    host.sync()
    crm = host.store.read().crm
    idle = Outcome("idle")
    assert alert.verdict(idle, None, crm, CALENDAR, False, NOW, False)[0] == alert.HEALTHY
    assert alert.verdict(idle, None, crm, CALENDAR, True, NOW, False)[1] == "mail_unread"
    stale = NOW + alert.STALE_MAIL + timedelta(minutes=1)
    assert alert.verdict(idle, None, crm, CALENDAR, False, stale, False)[1] == "mail_unread"


def test_a_suspension_after_a_failed_sign_in_keeps_counting(tmp_path):
    host, box, clock = service(tmp_path)
    auth = FakeRuntime(RunResult(1, stderr="401 unauthorized"))
    auth.classify_failure = lambda diagnostics: FailureClass.AUTH
    assert cycle(host, auth).failure == FailureClass.AUTH
    assert not (host.store.directory / "active").exists()
    for _ in range(6):
        clock.later(10)
        assert cycle(host).status == "suspended"
    (sent,) = alerts_sent(box)
    assert "failed:auth" in sent.body and "suspended_after_auth" in sent.body


def test_a_suspension_chosen_by_a_person_never_alerts(tmp_path):
    host, box, clock = service(tmp_path)
    broken(host)
    cycle(host)
    (host.store.directory / "active").unlink()
    for _ in range(20):
        clock.later(10)
        cycle(host)
    assert not box.sent and state(host)["since"]


# Messages set aside


def test_each_message_set_aside_is_announced_once_with_its_crm_id():
    st = alert.evaluate({}, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1"])
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1", "aside-2"])
    (message,) = st["queue"]
    assert (
        message["ids"] == ["aside-1", "aside-2"] and "2 messages were set aside" in message["text"]
    )
    message["tried"] = NOW.isoformat()
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1", "aside-2"])
    assert len(st["queue"]) == 1
    # Closed, then set aside again: a person hears of it again.
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-2"])
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1", "aside-2"])
    assert [m.get("ids") for m in st["queue"]] == [["aside-1", "aside-2"], ["aside-1"]]


def test_each_uncertain_send_is_announced_once_at_any_hour():
    night = NOW.replace(month=12, day=25, hour=3)
    st = alert.evaluate({}, alert.HEALTHY, "idle", night, CALENDAR, [], None, ["step-2"])
    st = alert.evaluate(st, alert.HEALTHY, "idle", night, CALENDAR, [], None, ["step-2"])
    (message,) = st["queue"]
    assert alert.subject(message).startswith("Agent send without a certain outcome")
    assert "step-2" in message["text"] and "close-from-copy" in message["text"]
    assert not st.get("since")


def test_a_message_set_aside_by_the_scan_reaches_the_operator(tmp_path):
    host, box, clock = service(tmp_path)
    for name, date in (("other", NOW), ("stop", None)):
        box.deliver(
            host.mail.sender,
            "INBOX",
            message_id=f"<{name}@harbor-view.example>",
            sender=("pat@glass-bay.example",),
            to=(host.mail.sender,),
            date=date,
            body="Stop emailing us.",
        )
    cycle(host)
    clock.later(61)
    cycle(host)
    crm = host.store.read().crm
    (key,) = [k for k in crm.messages if k.startswith("aside-")]
    (sent,) = [m for m in alerts_sent(box) if m.subject.startswith("Agent mail set aside")]
    assert key in sent.body and "close-set-aside" in sent.body
    assert "pat" not in sent.body and "glass-bay" not in sent.body


# Delivery


class Crash(RuntimeError):
    pass


def stop_for_an_hour(host, clock):
    """Every run fails before its work, while the mailbox, Sent included, stays readable."""

    def crash():
        raise Crash("scan crashed")

    host.sync = crash
    for _ in range(7):
        with pytest.raises(Crash):
            host.cycle(demo.offline())
        clock.later(10)


def test_an_alert_whose_answer_was_lost_is_found_in_sent_and_not_sent_twice(tmp_path):
    host, box, clock = service(tmp_path)
    original = host.mail.send

    def lost(message):
        original(message)
        raise MailError("answer lost")

    host.mail.send = lost
    stop_for_an_hour(host, clock)
    assert len(alerts_sent(box)) == 1 and state(host)["lastError"]["type"] == "MailError"
    host.mail.send = original
    with pytest.raises(Crash):
        host.cycle(demo.offline())
    assert len(alerts_sent(box)) == 1 and not state(host)["queue"]
    assert state(host)["lastError"] is None


def test_an_alert_not_yet_in_sent_waits_then_goes_again(tmp_path):
    host, box, clock = service(tmp_path)
    original = host.mail.send

    def refused(message):
        raise MailError("refused")

    host.mail.send = refused
    stop_for_an_hour(host, clock)
    assert not alerts_sent(box) and state(host)["queue"][0]["tried"]
    host.mail.send = original
    clock.now -= timedelta(minutes=8)
    with pytest.raises(Crash):
        host.cycle(demo.offline())
    # Two minutes after the try, a missing copy proves nothing yet.
    assert not alerts_sent(box) and state(host)["lastError"]["type"] == "PendingDelivery"
    clock.later(alert.RECHECK.total_seconds() / 60)
    with pytest.raises(Crash):
        host.cycle(demo.offline())
    (sent,) = alerts_sent(box)
    assert sent.subject.endswith(f"[{state(host)['lastSent']['code']}]")


def test_an_unreadable_sent_folder_never_sends_twice(tmp_path):
    host, box, clock = service(tmp_path)
    original = host.mail.send

    def lost(message):
        original(message)
        raise MailError("answer lost")

    host.mail.send = lost
    stop_for_an_hour(host, clock)
    host.mail.send = original
    broken(host)
    for _ in range(5):
        clock.later(10)
        cycle(host)
    assert len(alerts_sent(box)) == 1 and state(host)["lastError"]["type"] == "MailError"


def test_the_file_channel_writes_each_message_once(tmp_path):
    host, box, clock = service(tmp_path, section='[alerts]\nchannel = "file"\n')
    broken(host)
    for _ in range(10):
        cycle(host)
        clock.later(10)
    lines = (host.store.directory / alert.FILE).read_text().splitlines()
    (line,) = [json.loads(x) for x in lines]
    assert line["subject"].startswith("Agent stopped") and not box.sent


def test_a_restart_before_the_alert_left_says_it_was_not_delivered():
    st = {}
    for minutes in range(0, 70, 10):
        st = alert.evaluate(
            st, alert.BLOCK, "stalled", NOW + timedelta(minutes=minutes), CALENDAR, []
        )
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW + timedelta(minutes=70), CALENDAR, [])
    (message,) = st["queue"]
    assert message["kind"] == "restart" and "not confirmed delivered" in message["text"]


def test_the_cycle_never_stops_for_its_alerts(tmp_path):
    host, _, _ = service(tmp_path)
    (host.store.directory / alert.STATE).mkdir()
    assert cycle(host).status in ("completed", "idle", "reserved")
    host.mail.send = None
    broken(host)
    with pytest.raises(MailError):
        host.cycle(demo.offline())


def test_a_busy_run_says_nothing(tmp_path):
    host, _, _ = service(tmp_path)
    crm = host.store.read().crm
    assert alert.verdict(Outcome("busy"), None, crm, CALENDAR, True, NOW, True)[0] is None


def test_an_edit_of_the_alerts_nobody_adopted_is_not_used(tmp_path):
    host, box, clock = service(tmp_path)
    toml = host.profile / "profile.toml"
    toml.write_text(toml.read_text().replace(OPS, "other@corvino-labs.example"))
    # A new host process reads the edited file.
    host = Delivery(host.store, host.profile, host.mail, clock)
    # Every run now stops on the profile mismatch, and the alert goes where it was adopted.
    for _ in range(7):
        with pytest.raises(CommandRejected, match="trusted profile"):
            host.cycle(demo.offline())
        clock.later(10)
    assert [m.to for m in box.sent if "AL" in m.subject] == [OPS]


def test_a_watch_waits_for_a_slower_one_and_judges_its_own_run(tmp_path, monkeypatch):
    host, _, _ = service(tmp_path)
    tries = []
    real = alert._try_lock

    def slow(handle):
        tries.append(1)
        return len(tries) > 3 and real(handle)

    monkeypatch.setattr(alert, "_try_lock", slow)
    monkeypatch.setattr(alert, "sleep", lambda seconds: None)
    broken(host)
    cycle(host)
    assert len(tries) == 4 and state(host)["since"] == NOW.isoformat()


def test_a_busy_run_leaves_the_state_alone(tmp_path):
    host, _, _ = service(tmp_path)
    alert.watch(host, Outcome("busy"))
    assert not (host.store.directory / alert.STATE).exists()


def test_two_messages_of_the_same_second_have_their_own_codes():
    st = alert.evaluate({}, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1"])
    st["queue"][0]["tried"] = NOW.isoformat()
    st = alert.evaluate(st, alert.HEALTHY, "idle", NOW, CALENDAR, ["aside-1", "aside-2"])
    first, second = (m["code"] for m in st["queue"])
    assert first != second


def test_a_line_cut_by_a_crash_does_not_stop_the_file_channel(tmp_path):
    channel = alert.FileChannel(tmp_path / alert.FILE)
    (tmp_path / alert.FILE).write_text('{"code": "AL1", "subj')
    message = {"kind": "block", "code": "AL2", "text": "Stopped."}
    assert not channel.delivered(message)
    channel.send(message)
    assert channel.delivered(message)
    assert json.loads((tmp_path / alert.FILE).read_text().splitlines()[1])["code"] == "AL2"


def test_a_day_with_nothing_permitted_never_alerts(tmp_path):
    """The demo runs whole, then finds no permitted work again and again: no fault."""
    host, box, clock = service(tmp_path)
    for _ in range(30):
        cycle(host)
        clock.later(10)
    assert not alerts_sent(box)


def test_waiting_is_healthy_for_its_lane_and_a_stall_proves_only_the_scan(tmp_path):
    host, _, _ = service(tmp_path)
    host.sync()
    crm = host.store.read().crm
    blocked = Outcome("blocked")
    assert alert.verdict(blocked, None, crm, CALENDAR, False, NOW, False, True) == (
        alert.HEALTHY,
        "waiting",
    )
    assert alert.verdict(Outcome("stalled"), None, crm, CALENDAR, False, NOW, False)[0] == (
        alert.NEUTRAL
    )
    assert alert.verdict(blocked, None, crm, CALENDAR, False, NOW, False) == (
        alert.BLOCK,
        "blocked",
    )


@pytest.mark.parametrize("other", ["waiting", "completed"])
def test_a_fault_in_one_lane_alerts_while_another_lane_runs(other):
    st = {}
    for minutes in range(0, 70, 10):
        at = NOW + timedelta(minutes=minutes)
        if minutes % 20 == 0:
            st = alert.evaluate(st, alert.BLOCK, "blocked", at, CALENDAR, [], "outreach")
        else:
            st = alert.evaluate(st, alert.HEALTHY, other, at, CALENDAR, [], "research")
    (message,) = st["queue"]
    assert message["kind"] == "block" and "60 minutes" in message["text"]
    at = NOW + timedelta(minutes=80)
    st = alert.evaluate(st, alert.NEUTRAL, "stalled", at, CALENDAR, [])
    assert len(st["queue"]) == 1 and st["since"]
    # The lane at fault runs well again: the stop ends with its notice.
    st = alert.evaluate(st, alert.HEALTHY, "completed", at, CALENDAR, [], "outreach")
    assert [m["kind"] for m in st["queue"]] == ["restart"] and "since" not in st


def test_a_fault_everywhere_ends_with_any_run_past_the_scan():
    st = alert.evaluate({}, alert.BLOCK, "error:Crash", NOW, CALENDAR, [])
    st = alert.evaluate(st, alert.NEUTRAL, "stalled", NOW, CALENDAR, [])
    assert "since" not in st


def test_a_model_that_writes_the_host_words_is_not_waiting(tmp_path):
    """Only the host's own answers wait. A model answer with the same text is a stop."""
    host, box, clock = service(tmp_path)
    mimic = FakeRuntime(RunResult(0, "BLOCKED: no permitted action"))
    for _ in range(7):
        assert cycle(host, mimic).status == "blocked"
        clock.later(10)
    (sent,) = alerts_sent(box)
    assert "Reason: blocked" in sent.body


def test_one_unreadable_message_sends_only_its_set_aside_notice(tmp_path):
    host, box, clock = service(tmp_path)
    for name, date in (("other", NOW), ("stop", None)):
        box.deliver(
            host.mail.sender,
            "INBOX",
            message_id=f"<{name}@harbor-view.example>",
            sender=("pat@glass-bay.example",),
            to=(host.mail.sender,),
            date=date,
            body="Stop emailing us.",
        )
    for _ in range(15):
        cycle(host)
        clock.later(12)
    subjects = [m.subject for m in alerts_sent(box)]
    assert len(subjects) == 1 and subjects[0].startswith("Agent mail set aside")


def test_a_message_that_stays_held_is_a_stop_once_it_could_have_been_set_aside(tmp_path):
    host, box, clock = service(tmp_path)
    box.deliver(
        host.mail.sender,
        "INBOX",
        message_id="<two@harbor-view.example>",
        sender=("pat@glass-bay.example", "lee@glass-bay.example"),
        to=(host.mail.sender,),
        body="Two senders.",
    )
    for _ in range(14):
        cycle(host)
        clock.later(10)
    (sent,) = alerts_sent(box)
    assert "mail_unread" in sent.body


def test_an_unadopted_send_mailbox_sends_no_alert(tmp_path):
    host, box, clock = service(tmp_path)
    toml = host.profile / "profile.toml"
    old = host.mail.sender
    toml.write_text(
        toml.read_text().replace(f'send = "{old}"', 'send = "new@corvino-labs.example"')
    )
    rules = OperationsProfile.load(host.profile)
    host = Delivery(host.store, host.profile, MailBinding(rules.profile, box), clock)
    for _ in range(8):
        with pytest.raises(CommandRejected, match="trusted profile"):
            host.cycle(demo.offline())
        clock.later(10)
    assert not box.sent and state(host)["lastError"]["type"] == "CommandRejected"


@pytest.mark.parametrize("failure", ["auth", "network", "configuration"])
def test_a_failure_of_every_lane_ends_with_a_run_of_another(failure):
    st = alert.evaluate({}, alert.BLOCK, "failed:" + failure, NOW, CALENDAR, [], "replies")
    assert st["faults"] == [alert.EVERYWHERE]
    st = alert.evaluate(st, alert.HEALTHY, "completed", NOW, CALENDAR, [], "outreach")
    assert "since" not in st


def test_a_failure_of_one_run_stays_with_its_lane():
    st = alert.evaluate({}, alert.BLOCK, "failed:timeout", NOW, CALENDAR, [], "replies")
    st = alert.evaluate(st, alert.HEALTHY, "completed", NOW, CALENDAR, [], "outreach")
    assert st["faults"] == ["replies"] and st["since"]


def test_a_lane_that_keeps_crashing_alerts_while_another_runs():
    st = {}
    for minutes in range(0, 70, 10):
        at = NOW + timedelta(minutes=minutes)
        if minutes % 20 == 0:
            st = alert.evaluate(st, alert.BLOCK, "error:ValueError", at, CALENDAR, [], "outreach")
        else:
            st = alert.evaluate(st, alert.HEALTHY, "completed", at, CALENDAR, [], "replies")
    assert [m["kind"] for m in st["queue"]] == ["block"]


def test_an_error_inside_a_lane_is_judged_as_that_lane(tmp_path, monkeypatch):
    host, _, _ = service(tmp_path)
    judged = []
    watch = alert.watch

    def spy(host, outcome, error=None, waiting=False, lane=None):
        judged.append((type(error).__name__, lane))
        watch(host, outcome, error, waiting, lane)

    monkeypatch.setattr(alert, "watch", spy)
    with pytest.raises(ValueError):
        host.cycle(FakeRuntime(RunResult(0, "not json at all")))
    assert judged == [("ValueError", Lane.OUTREACH)]
    assert state(host)["faults"] == ["outreach"]
