import json

import pytest

from sdr_core.core.codec import decode
from sdr_core.lanes.queue import Lane, Snapshot, choose_lane, fingerprint, load_queue


@pytest.mark.parametrize("state", ["owner", "closed"])
def test_waiting_message_is_not_necessarily_actionable(state):
    queue = decode(
        Snapshot,
        {"replies": [{"id": "m1", "state": state}], "newContacts": ["p1"], "sendableNow": 1},
    )
    naive_lane = Lane.REPLIES if queue.replies else Lane.OUTREACH
    assert naive_lane is Lane.REPLIES
    assert choose_lane(queue) is Lane.OUTREACH
    assert fingerprint(queue, Lane.REPLIES) == fingerprint(Snapshot(), Lane.REPLIES)


def test_stalled_replies_let_the_next_lane_with_work_run():
    queue = decode(
        Snapshot,
        {
            "replies": [{"id": "m1", "state": "owner"}, {"id": "m2", "state": "agent"}],
            "sendableNow": 1,
            "followUps": ["p1"],
            "toResearch": ["p2"],
        },
    )
    assert choose_lane(queue) is Lane.REPLIES
    assert choose_lane(queue, {Lane.REPLIES}) is Lane.OUTREACH
    assert choose_lane(queue, {Lane.REPLIES, Lane.OUTREACH}) is Lane.RESEARCH
    assert choose_lane(queue, set(Lane)) is None


@pytest.mark.parametrize(
    ("data", "lane"),
    [
        ({}, None),
        ({"reminders": ["p1"]}, Lane.REPLIES),
        ({"reportDue": True}, Lane.REPLIES),
        ({"followUps": ["p1"]}, None),
        ({"sendableNow": 1}, None),
        ({"followUps": ["p1"], "sendableNow": 1, "needProspects": True}, Lane.OUTREACH),
        ({"prospectingDue": True}, Lane.RESEARCH),
        ({"needProspects": True}, Lane.RESEARCH),
    ],
)
def test_queue_snapshot(tmp_path, data, lane):
    path = tmp_path / "queue.json"
    path.write_text(json.dumps(data))
    assert choose_lane(load_queue(path)) is lane


def test_stall_depends_on_identity_not_count_order_or_other_lanes():
    def digest(*ids, report=False):
        queue = decode(Snapshot, {"toResearch": list(ids), "reportDue": report})
        return fingerprint(queue, Lane.RESEARCH)

    assert digest("a", "b") == digest("b", "a", report=True)
    assert digest("a", "b") != digest("a", "c")


@pytest.mark.parametrize(
    "data",
    [
        {"sendableNow": True},
        {"sendableNow": -1},
        {"replies": [{"id": "m"}]},
        {"replies": [{"id": "m", "state": "unknown"}]},
        {"replies": [{"id": "m", "state": "owner"}, {"id": "m", "state": "agent"}]},
        {"unexpected": True},
        {"toResearch": ["private text"]},
    ],
)
def test_malformed_snapshot_fails_closed(tmp_path, data):
    path = tmp_path / "queue.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=r"^invalid queue snapshot$"):
        load_queue(path)


def test_duplicate_disposition_is_ambiguous(tmp_path):
    path = tmp_path / "queue.json"
    path.write_text('{"replies":[{"id":"m","state":"closed","state":"agent"}]}')
    with pytest.raises(ValueError):
        load_queue(path)
