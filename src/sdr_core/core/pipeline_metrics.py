"""Owner metrics derived from accepted mail and classified inbound messages."""

from datetime import datetime, timedelta
from statistics import median

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import Category, CrmState, Outreach, Reply, SequenceStep
from sdr_core.profile.calendar import BusinessCalendar, utc


def pipeline_metrics(
    crm: CrmState, accepted: list[Outreach], inbound, calendar: BusinessCalendar, now: datetime
) -> JsonObject:
    day = calendar.local_date(now)
    contacted = set()
    first_days = []
    answers = {}
    for item in accepted:
        at = utc(item.receipt.accepted_at)
        if at > now:
            continue
        if isinstance(item.purpose, SequenceStep):
            contacted.add(item.prospect_id)
            if item.purpose.number == 1:
                first_days.append(calendar.local_date(at))
        elif isinstance(item.purpose, Reply):
            key = item.purpose.message_id
            answers[key] = min(answers.get(key, at), at)

    stalled = None
    if first_days:
        last = max(first_days)
        days = sum(calendar.is_workday(day - timedelta(days=i)) for i in range((day - last).days))
        if days >= 2:
            stalled = {"lastContact": last.isoformat(), "workdays": days}

    replied = set()
    interested = set()
    hours = []
    unanswered = 0
    for message, category in inbound:
        at = utc(message.at)
        if at > now or category not in (Category.REPLY, Category.REFUSAL, Category.OPT_OUT):
            continue
        replied.update(message.prospect_ids)
        if category != Category.REPLY:
            continue
        interested.update(message.prospect_ids)
        if (day - calendar.local_date(at)).days < 28:
            answer = answers.get(message.id)
            if answer is None or answer < at:
                unanswered += 1
            else:
                hours.append(calendar.working_minutes(at, answer) / 60)

    won = set()
    offered = set()
    qualified = set()
    for pid in contacted & crm.deals.keys():
        deal = crm.deals[pid]
        if deal.stage == "won":
            won.add(pid)
        if deal.stage == "offer" or getattr(deal, "offered_at", None):
            offered.add(pid)
        if (
            deal.stage in ("qualified", "call_booked")
            or getattr(deal, "qualified_at", None)
            or getattr(deal, "opportunity", False)
        ):
            qualified.add(pid)
    offered |= won
    qualified |= offered
    interested |= qualified
    replied |= interested
    return {
        "firstContactsStalled": stalled,
        "funnel": {
            "contacted": len(contacted),
            "replied": len(contacted & replied),
            "interested": len(contacted & interested),
            "qualified": len(qualified),
            "offers": len(offered),
            "won": len(won),
        },
        "replyTime": {
            "answered": len(hours),
            "unanswered": unanswered,
            "medianHours": round(median(hours), 2) if hours else None,
            "maxHours": round(max(hours), 2) if hours else None,
        },
    }
