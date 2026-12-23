"""Inbound mail as observed through the command log, outbox and suppression list."""

import time

import pytest
from drive import AGENT, START, Crm
from samples import research

from sdr_core.core.codec import DecodeError, encode
from sdr_core.core.commands import rebuild
from sdr_core.core.inbound import sequence_halt
from sdr_core.core.model import CommandRejected, EmailAddress, OutreachStatus, Stage
from sdr_core.core.store import Store
from sdr_core.core.suppression import is_suppressed

BUYER = EmailAddress("buyer@acme.example")
OTHER = EmailAddress("ops@acme.example")
DAEMON = EmailAddress("mailer-daemon@relay.test")
READY, STOPPED = OutreachStatus.READY, OutreachStatus.STOPPED


# The 42 original wording cases, grouped by the action the owner should see.
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "Cancellate il mio recapito dagli archivi e non scrivetemi più.", id="it-both"
        ),
        pytest.param("Eliminate i miei dati personali dal gestionale.", id="it-eliminate"),
        pytest.param("Richiedo la cancellazione dei miei dati personali.", id="it-formal"),
        pytest.param("Salve, chiedo di cancellare i miei dati dai registri.", id="it-records"),
        pytest.param("Art. 17 GDPR: chiedo la cancellazione dei miei dati.", id="it-gdpr"),
        pytest.param("Cancellate i miei dati!", id="it-imperative"),
        pytest.param("Cancellate la mia email dalla rubrica.", id="it-email"),
        pytest.param("Gentile Lea, la prego di cancellare i miei dati.", id="it-polite"),
        pytest.param("Se non disturbo, vi chiedo di eliminare i miei dati.", id="it-clause"),
        pytest.param("Diritto all'oblio: eliminate ogni mio dato, grazie.", id="it-all"),
        pytest.param("Vorrei che cancellaste i miei dati, grazie.", id="it-subjunctive"),
        pytest.param("Please delete my data from the directory.", id="en-delete"),
        pytest.param("Bitte löschen Sie meine Daten aus Ihrem System.", id="de-delete"),
    ],
)
def test_erasure_wordings(body):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    assert crm.ingest("m1", body)["category"] == "opt_out"
    assert is_suppressed(crm.state, BUYER) == "opt_out"
    (task,) = crm.state.erasure_tasks.values()
    assert task.address == BUYER and task.prospect_ids == (prospect,)
    assert task.message_id == "m1" and task.closed_at is None
    assert crm.rebuilds()


@pytest.mark.parametrize(
    ("body", "category"),
    [
        pytest.param("Non vi chiedo di cancellare il mio recapito.", "reply", id="it-denied"),
        pytest.param("Vi prego di non scrivermi più.", "opt_out", id="it-no-mail"),
        pytest.param("Un esempio:\n> Cancellate i miei dati.", "reply", id="it-quote"),
        pytest.param("Cancellate la riunione del 12.", "reply", id="it-meeting"),
        pytest.param("Abbiamo cancellato la fiera di aprile.", "reply", id="it-past"),
        pytest.param("Ho eliminato il mio indirizzo vecchio.", "reply", id="it-old-address"),
        pytest.param(
            "Se in futuro chiedo di cancellare i miei dati, come fate?", "reply", id="it-if"
        ),
        pytest.param(
            "Un cliente domanda. Cancellate i dati dagli archivi?", "reply", id="it-client"
        ),
        pytest.param("Non mandatemi altre proposte!", "opt_out", id="it-proposals"),
        pytest.param("Non scriveteci più, per favore.", "opt_out", id="it-plural"),
        pytest.param("Basta così.", "opt_out", id="it-enough"),
        pytest.param("Basta così! Grazie.", "opt_out", id="it-enough-thanks"),
        pytest.param("Per ora basta così, a giugno ci sentiamo.", "reply", id="it-temporary"),
        pytest.param("Mi manda il link? Poi non mandatemi altre proposte.", "reply", id="it-link"),
        pytest.param("Toglietemi dalla lista, per cortesia.", "opt_out", id="it-list"),
        pytest.param("Please remove me from this list.", "opt_out", id="en-list"),
        pytest.param("UNSUBSCRIBE!", "opt_out", id="en-unsubscribe"),
        pytest.param("Le chiedo di non scrivermi più!", "opt_out", id="it-never"),
        pytest.param("Le chiedo di non scrivermi più tardi di lunedì.", "reply", id="it-deadline"),
        pytest.param("Cancellami!", "opt_out", id="it-cancel"),
        pytest.param("Non scriveteci piu', grazie.", "opt_out", id="it-ascii"),
        pytest.param("Merci de me désinscrire de la liste.", "opt_out", id="fr-list"),
        pytest.param("Quiero darme de baja.", "opt_out", id="es-list"),
        pytest.param("Não quero receber mais mensagens.", "opt_out", id="pt-no-mail"),
        pytest.param("Bitte keine weiteren E-Mails an uns.", "opt_out", id="de-no-mail"),
        pytest.param("Non sono interessata solo ai corsi, anche ai libri.", "reply", id="it-only"),
        pytest.param("Grazie, non siamo interessati.", "refusal", id="it-refusal"),
        pytest.param("Cancellami la riunione di stasera.", "reply", id="it-cancel-meeting"),
        pytest.param("Sono fuori ufficio ma vi rispondo ora: va bene.", "reply", id="it-human"),
    ],
)
def test_no_erasure_wordings(body, category):
    crm = Crm()
    assert crm.ingest("m1", body)["category"] == category
    assert is_suppressed(crm.state, BUYER) == (None if category == "reply" else category)
    assert not crm.state.erasure_tasks


# Extend deletion coverage to the other three languages of the stop list.
@pytest.mark.parametrize(
    "body",
    [
        pytest.param("Veuillez supprimer mes données personnelles.", id="fr-delete"),
        pytest.param("Por favor, borren todos mis datos.", id="es-delete"),
        pytest.param("Por favor, apaguem todos os meus dados.", id="pt-delete"),
    ],
)
def test_unknown_sender_erasure_is_a_task_without_a_new_lead(body):
    crm = Crm()
    crm.ingest("m1", body, in_reply_to=None)
    crm.ingest("m1", body, in_reply_to=None)
    assert not crm.state.prospects
    (task,) = crm.state.erasure_tasks.values()
    assert task.address == BUYER and not task.prospect_ids
    assert is_suppressed(crm.state, BUYER) == "opt_out"
    assert crm.rebuilds()


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"subject": "Fuori ufficio: laboratorio"}, id="it-away"),
        pytest.param({"subject": "Automatic reply: lab"}, id="en-auto"),
        pytest.param({"body": "Messaggio automatico: torno martedì."}, id="it-body"),
        pytest.param({"headers": {"Auto-Submitted": "auto-replied"}}, id="auto-submitted"),
        pytest.param({"headers": {"X-Autoreply": "yes"}}, id="x-autoreply"),
        pytest.param({"headers": {"Precedence": "auto_reply"}}, id="precedence"),
    ],
)
def test_auto_reply_keeps_sequence_until_a_colleague_answers(changes):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER, thread="t1")
    reply = crm.ingest("m1", **({"body": "Back on Tuesday.", "threadId": "t1"} | changes))
    assert reply["category"] == "auto_reply"
    assert not crm.state.classifications["m1"].category.is_human
    assert crm.state.prospects[prospect].stage is Stage.TO_CONTACT
    assert crm.status("O1") is READY
    assert sequence_halt(crm.state, prospect) is None
    crm.ingest("m2", "I will handle this.", sender=OTHER, threadId="t1")
    assert crm.state.prospects[prospect].stage is Stage.REPLIED
    assert crm.status("O1") is STOPPED
    assert sequence_halt(crm.state, prospect).message_id == "m2"


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"headers": {"Auto-Submitted": "auto-replied"}}, id="auto-submitted"),
        pytest.param({"subject": "Automatic reply: lab"}, id="en-auto"),
    ],
)
def test_an_automatic_reply_without_text_waits_for_a_person_and_holds_only_its_own(changes):
    """Only a header or a subject says nobody wrote it. A person may be behind it."""
    crm = Crm()
    prospect = crm.prospect(BUYER)
    other = crm.prospect("lee@harbor-view.example", name="Harbor View")
    crm.outreach("O1", prospect, BUYER, thread="t1")
    crm.outreach("O2", other, "lee@harbor-view.example", thread="t2")
    reply = crm.ingest("m1", **({"body": "", "threadId": "t1"} | changes))
    assert reply["category"] == "needs_review"
    assert crm.state.classifications["m1"].evidence == "an automatic reply without text"
    assert crm.status("O1") is STOPPED
    assert crm.status("O2") is READY


def test_colleague_opt_out_stops_the_thread_found_through_a_sent_copy():
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER)
    crm.ingest("sent", "Hello", sender=AGENT, direction="outbound", to=[BUYER], threadId="t1")
    assert crm.status("O1") is READY
    crm.ingest("m2", "Non scriveteci più.", sender=OTHER, threadId="t1")
    assert crm.status("O1") is STOPPED
    assert sequence_halt(crm.state, prospect).category == "opt_out"
    assert is_suppressed(crm.state, OTHER) == "opt_out"
    assert is_suppressed(crm.state, BUYER) is None


def test_erasure_has_one_task_even_if_address_and_thread_link_two_prospects():
    crm = Crm()
    first, second = crm.prospect(BUYER), crm.prospect(OTHER)
    crm.outreach("O1", first, BUYER, thread="t1")
    crm.ingest("m1", "Delete my data.", sender=OTHER, threadId="t1")
    (task,) = crm.state.erasure_tasks.values()
    assert task.address == OTHER and set(task.prospect_ids) == {first, second}
    assert crm.status("O1") is STOPPED


@pytest.mark.parametrize(
    "body",
    [
        "Non vogliamo più ricevere queste mail.",
        "Non desideriamo essere contattati.",
        "Vi chiedo di cancellarci dalla lista.",
        "Vorremmo toglierci dall'elenco.",
        "Non vogliamo ricevere altre offerte.",
        "Non vogliamo ricevere nulla da voi.",
        "No queremos recibir vuestras ofertas.",
        "Remove us from your CRM.",
        "Please remove us from your list.",
        "Unsubscribe us",
        "Don't contact us anymore.",
        "Please stop writing to us.",
        "Ne nous écrivez plus.",
        "Nous ne souhaitons plus recevoir vos offres.",
        "No queremos recibir más correos.",
        "Queremos darnos de baja.",
        "Não queremos receber mais propostas.",
        "Bitte entfernen Sie uns aus der Liste.",
    ],
)
def test_a_company_can_opt_out_as_us(body):
    crm = Crm()
    assert crm.ingest("m1", body)["category"] == "opt_out"
    assert is_suppressed(crm.state, BUYER) == "opt_out"


@pytest.mark.parametrize(
    "body",
    [
        "Please do not contact me by phone.",
        "Please do not contact me\nby phone.",
        "Do not contact us before September, we are closed.",
        "Please stop sending me PDFs, I cannot open them.",
        "Non contattatemi per telefono.",
        "Ne me contactez plus par téléphone.",
        "Bitte kontaktieren Sie mich nicht mehr telefonisch.",
        "Please don't contact us before 9, after that call me.",
        "Not interested in the panels. Do you also offer curtains?",
        "Our n\ufffdw hall opens in May.",
    ],
)
def test_a_partial_or_unclear_stop_halts_without_blocking(body):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER)
    assert crm.ingest("m1", body)["category"] == "needs_review"
    assert crm.status("O1") is STOPPED
    assert sequence_halt(crm.state, prospect) and not crm.state.suppressions


@pytest.mark.parametrize(
    "body",
    [
        "Do not contact me by phone or email.",
        "Do not contact me by phone or otherwise.",
        "Do not contact me by phone; leave me alone.",
        "Non contattatemi per telefono, non scrivetemi.",
        "Non contattatemi per telefono. Non inviatemi altre offerte.",
        "Non contattatemi per telefono. Non disturbate.",
        "No me contacten m\u00e1s por tel\u00e9fono. Tampoco por correo.",
        "Do not contact me again, not even by phone, and delete my number.",
        "Please stop emailing me before I complain.",
        "Do not contact me by phone. Unsubscribe me.",
        "Don't contact me in any way, by phone least of all.",
        "Remove me from your list before Friday.",
        "Delete my data. Do not contact me by phone.",
        "Stop\ufffd",
        "Do not contact me again, as I told you on the phone.",
        "I asked you before, do not contact me again.",
        "Do not contact me until further notice.",
        "Ya se lo dije por tel\u00e9fono, no me contacten m\u00e1s.",
        "Non mi contattate, nemmeno per telefono.",
        "I do not want any emails. Do not contact me by phone.",
        "Not interested. Do not contact me by phone.",
        "Do not contact us again\nAcme\nOpen until 6 June",
        "Non contattatemi pi\u00f9\nPer telefono: 555 0100",
        "Bitte kontaktieren Sie mich nicht mehr\nMax Muster\nErreichbar bis 17 Uhr",
    ],
)
def test_a_limit_never_weakens_a_full_stop(body):
    crm = Crm()
    assert crm.ingest("m1", body)["category"] == "opt_out"


@pytest.mark.parametrize(
    "body",
    [
        "Vorremmo toglierci un dubbio: quanto costa?",
        "Could you remove us from the waiting list and book Monday?",
        "Non vogliamo ricevere offerte generiche: ci mandi un preventivo.",
        "Può aiutarci a toglierci dei problemi di eco?",
        "Non vogliamo ricevere fornitori prima delle 10, passi dopo.",
        "No queremos recibir la muestra en marzo, mejor en abril.",
    ],
)
def test_an_ordinary_sentence_about_us_is_not_an_opt_out(body):
    assert Crm().ingest("m1", body)["category"] == "reply"


def test_a_question_mark_inside_a_link_does_not_soften_a_refusal():
    result = Crm().ingest("m1", "Not interested. https://acme.example/?ref=mail")
    assert result["category"] == "refusal"


def test_an_answer_to_us_is_a_reply_whatever_its_subject():
    crm = Crm()
    for key, subject in (("m1", "Re: Invoice"), ("m2", "Re: Our newsletter")):
        assert crm.ingest(key, "Which day suits you?", subject=subject)["category"] == "reply"
    other = crm.ingest("m3", "See attached.", subject="Invoice", in_reply_to=None)
    assert other["category"] == "admin"


ENDS_THE_TEXT = ("On Monday Lea wrote:", "Il 12 Lea ha scritto:", "From: Lea")


@pytest.mark.parametrize(
    "separator",
    [
        "On Monday Lea wrote:",
        "Il 12 Lea ha scritto:",
        "From: Lea",
        "Von: Lea",
        "De : Lea",
        "Am 12.01.2027 um 10:00 schrieb Lea:",
        "Le 12 janvier 2027 à 10:00, Lea a écrit :",
        "El 12 ene 2027, Lea escribió:",
        "Em 12 de jan. de 2027, Lea escreveu:",
        "On Tue, 12 Jan 2027 at 10:00, Lea Long-Name\n<lea@seller.test> wrote:",
        "Il giorno mar 12 gen 2027 alle ore 10:00\nLea <lea@seller.test>\nha scritto:",
    ],
)
def test_only_the_new_reply_counts(separator):
    crm = Crm()
    result = crm.ingest(
        "m1", f"Please send details.\n{separator}\n> Unsubscribe\n> Delete my data."
    )
    assert result["category"] == "reply"
    unmarked = f"Please send details.\n{separator}\n" + "Unsubscribe\nDelete my data."
    expected = "reply" if separator in ENDS_THE_TEXT else "needs_review"
    assert crm.ingest("m2", unmarked)["category"] == expected
    spaced = unmarked.replace(separator, "\n" + separator)
    assert crm.ingest("m3", spaced)["category"] == expected
    assert not crm.state.erasure_tasks and not crm.state.suppressions


HEADERS = [
    "On Monday Lea wrote:",
    "From: Lea",
    "Von: Lea\nGesendet: Montag\nBetreff: Saal",
    "Am 12.01.2027 um 10:00 schrieb Lea:",
    "Le 12 janvier 2027 à 10:00, Lea a écrit :",
    "On Tue, 12 Jan 2027 at 10:00, Lea Long-Name\n<lea@seller.test> wrote:",
    "Op 12 jan. 2027 om 10:00 schreef Lea <lea@seller.test>:",
    "Van: Lea\nVerzonden: maandag\nOnderwerp: Zaal",
]


@pytest.mark.parametrize("header", HEADERS)
def test_an_answer_below_a_marked_quote_counts(header):
    quote = f"Hello,\n{header}\n\n> Are you open?\n> Unsubscribe\n\n"
    crm = Crm()
    assert crm.ingest("m1", quote + "What does it cost?")["category"] == "reply"
    assert crm.ingest("m2", quote + "Do not contact me again.")["category"] == "opt_out"


def test_a_quoted_line_that_the_mail_client_broke_is_not_a_stop():
    crm = Crm()
    body = "Which day suits you?\n\nOn Monday Lea wrote:\n> Corvino Labs, Bologna, Italy. If you\n"
    broken = body + "no longer wish to receive emails, reply STOP.\n"
    assert crm.ingest("m1", broken)["category"] == "needs_review"
    assert not crm.state.suppressions
    for key, quoted in (("m2", "Are you open?"), ("m3", "Best regards")):
        answer = f"Hello,\nOn Monday Lea wrote:\n> {quoted}\nDo not contact me again."
        assert crm.ingest(key, answer)["category"] == "opt_out"


def test_an_erasure_request_below_an_unmarked_quote_needs_a_person():
    body = "Hallo,\nAm 12.01.2027 schrieb Lea:\nGuten Tag\n\nPlease delete my data."
    assert Crm().ingest("m1", body)["category"] == "needs_review"


@pytest.mark.parametrize("header", HEADERS[-2:])
def test_our_closing_line_below_a_dutch_quote_header_is_not_their_stop(header):
    body = f"Wat kost dat?\n\n{header}\nGoedendag,\nwij maken zalen stil.\n\nUnsubscribe"
    crm = Crm()
    assert crm.ingest("m1", body)["category"] == "needs_review"
    assert not crm.state.suppressions


def test_a_stop_below_an_unmarked_quote_needs_a_person():
    # Nothing shows where the quote ends, so the words can be theirs or ours.
    crm = Crm()
    body = "Hallo,\nAm 12.01.2027 schrieb Lea:\nGuten Tag\n\nBitte nicht mehr schreiben."
    assert crm.ingest("m1", body)["category"] == "needs_review"
    assert not crm.state.suppressions


@pytest.mark.parametrize("structured", [True, False])
def test_permanent_bounce_overrides_auto_header_and_blocks_failed_recipient(structured):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER)
    body = "" if structured else f"Final-Recipient: rfc822; {BUYER}\nStatus: 5.1.1"
    crm.ingest(
        "dsn",
        body,
        sender=DAEMON,
        headers={"Auto-Submitted": "auto-replied"},
        deliveryStatus=[{"recipient": BUYER, "status": "5.1.1"}] if structured else [],
    )
    assert is_suppressed(crm.state, DAEMON) is None
    assert is_suppressed(crm.state, BUYER) == "hard_bounce"
    assert sequence_halt(crm.state, prospect).category == "hard_bounce"
    assert crm.status("O1") is STOPPED
    assert crm.state.prospects[prospect].stage is Stage.TO_CONTACT


def test_only_repeated_temporary_failure_of_the_same_recipient_halts_sequence():
    crm = Crm()
    prospect = crm.prospect(BUYER, OTHER)
    for key, recipient in [("d1", BUYER), ("d2", OTHER), ("d3", BUYER)]:
        crm.ingest(
            key, "", sender=DAEMON, deliveryStatus=[{"recipient": recipient, "status": "4.2.2"}]
        )
        if key != "d3":
            assert sequence_halt(crm.state, prospect) is None
    assert sequence_halt(crm.state, prospect).message_id == "d3"
    assert not crm.state.suppressions


def test_unresolved_delivery_report_needs_review_and_never_blocks_daemon():
    crm = Crm()
    result = crm.ingest("d1", "Delivery failed", sender=DAEMON, isDeliveryReport=True)
    assert result["category"] == "needs_review"
    assert not crm.state.suppressions


def test_later_reply_allows_an_explicit_release_only():
    crm = Crm()
    crm.ingest("m1", "Non scriveteci più.")
    crm.ingest("m2", "Abbiamo cambiato idea, ci inviate il preventivo?")
    assert is_suppressed(crm.state, BUYER) == "opt_out"
    assert crm.release(BUYER, message_id="m2")["released"] == "opt_out"
    assert is_suppressed(crm.state, BUYER) is None
    assert crm.rebuilds()


@pytest.mark.parametrize("manual", [True, False])
def test_erasure_survives_closure_and_later_reply(manual):
    crm = Crm()
    if manual:
        crm.ingest("m1", "Non scriveteci più, dimenticate tutto su di noi.")
        crm.run(
            "record_erasure_request",
            {
                "messageId": "m1",
                "address": BUYER,
                "request": "Erase all records.",
                "evidence": "Confirmed by phone.",
            },
        )
    else:
        crm.ingest("m1", "Cancellate tutti i miei dati.")
    (task,) = crm.state.erasure_tasks.values()
    crm.run("close_erasure_task", {"taskId": task.id, "outcome": "Completed."})
    crm.ingest("m2", "Ci inviate il preventivo?")
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id="m2")
    assert is_suppressed(crm.state, BUYER) == "opt_out"
    assert crm.rebuilds()


@pytest.mark.parametrize(
    "case", ["missing", "same", "older", "colleague", "auto", "outbound", "another-stop", "refusal"]
)
def test_an_opt_out_needs_the_senders_own_latest_human_reply(case):
    crm = Crm()
    crm.ingest("m1", "Non scriveteci più.")
    key = "m2"
    match case:
        case "missing":
            key = None
        case "same":
            key = "m1"
        case "older":
            crm.ingest(key, "Send details.", at=START)
        case "colleague":
            crm.ingest(key, "Send details.", sender=OTHER)
        case "auto":
            crm.ingest(key, "Away.", subject="Out of office")
        case "outbound":
            crm.ingest(key, "Send details.", direction="outbound")
        case "another-stop":
            crm.ingest(key, "Non scriveteci più, grazie.")
        case "refusal":
            crm.ingest(key, "Send details.")
            crm.ingest("m3", "Non siamo interessati.")
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id=key)
    assert is_suppressed(crm.state, BUYER) == "opt_out"


def test_a_hard_bounce_cannot_be_downgraded_by_opt_out_then_released():
    crm = Crm()
    crm.suppress(BUYER, "hard_bounce")
    crm.ingest("m1", "Non scriveteci più.")
    crm.ingest("m2", "Ci inviate il preventivo?")
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id="m2")
    assert is_suppressed(crm.state, BUYER) == "hard_bounce"


@pytest.mark.parametrize("invalid", [{"sender": [BUYER, OTHER]}, {"at": None}])
def test_shared_or_undated_reply_cannot_be_used_as_evidence(invalid):
    crm = Crm()
    crm.ingest("m1", "Non scriveteci più.")
    payload = {
        "id": "m2",
        "direction": "inbound",
        "sender": BUYER,
        "to": [AGENT],
        "subject": "Re: lab",
        "body": "Please send details.",
        "inReplyTo": "m1",
        "at": "2026-12-02T10:00:00Z",
    }
    with pytest.raises(DecodeError):
        crm.run("ingest_message", payload | invalid)
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id="m2")
    assert is_suppressed(crm.state, BUYER) == "opt_out"


def test_refusal_stops_sequence_without_marking_prospect_as_replied():
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER)
    crm.ingest("m1", "Grazie, non siamo interessati.")
    assert crm.state.prospects[prospect].stage is Stage.TO_CONTACT
    assert crm.status("O1") is STOPPED
    assert sequence_halt(crm.state, prospect).category == "refusal"


@pytest.mark.parametrize(
    ("subject", "body", "tasks"),
    [
        ("Unsubscribe", "", 0),
        ("Re: Automatic reply", "Stop.", 0),
        ("Re: Delivery status", "I want my personal data erased.", 1),
    ],
)
def test_a_second_stop_is_never_release_evidence(subject, body, tasks):
    crm = Crm()
    crm.ingest("first", "Please unsubscribe me.")
    crm.ingest("second", body, subject=subject)
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id="second")
    assert len(crm.state.erasure_tasks) == tasks
    assert is_suppressed(crm.state, BUYER) == "opt_out"


def test_an_equally_recent_refusal_prevents_release():
    crm = Crm()
    crm.ingest("first", "Unsubscribe")
    crm.ingest("ask", "Please send the offer.")
    crm.ingest("no", "Not interested.", at=crm.clock)
    with pytest.raises(CommandRejected):
        crm.release(BUYER, message_id="ask")
    assert is_suppressed(crm.state, BUYER) == "opt_out"


def test_mixed_delivery_report_blocks_only_permanent_failures():
    crm = Crm()
    crm.ingest(
        "dsn",
        f"Final-Recipient: rfc822; {OTHER}\r\nStatus: 4.1.1\r\n\r\n"
        f"Final-Recipient: rfc822; {BUYER}\r\nStatus: 5.1.1",
        sender=DAEMON,
        isDeliveryReport=True,
    )
    assert is_suppressed(crm.state, OTHER) is None
    assert is_suppressed(crm.state, BUYER) == "hard_bounce"


def test_repeated_delivery_links_tag_to_owner_task_once_and_rejects_conflicting_sender():
    crm = Crm()
    prospect = crm.prospect(BUYER)
    for _ in range(2):
        crm.ingest("same", "Please erase my data.", sender="buyer+mail@acme.example")
    with pytest.raises(CommandRejected):
        crm.ingest("same", "Please erase my data.", sender=OTHER)
    (task,) = crm.state.erasure_tasks.values()
    assert task.prospect_ids == (prospect,)
    assert is_suppressed(crm.state, BUYER) == "opt_out"
    assert crm.rebuilds()


def test_store_reopens_with_permanent_erasure_and_replayable_log(tmp_path):
    crm = Crm()
    crm.ingest("erase", "Delete my data.")
    crm.ingest("later", "Please send details.")
    store = Store(tmp_path)
    for revision, entry in enumerate(crm.ledger.values()):
        store.execute(revision, entry.command)
    snapshot = Store(tmp_path).read()
    assert snapshot.crm == crm.state == rebuild(snapshot.ledger.values())
    assert is_suppressed(snapshot.crm, BUYER) == "opt_out"
    assert len(snapshot.crm.erasure_tasks) == 1


def test_research_and_suppression_survive_interleaved_commands_and_replay(tmp_path):
    crm = Crm()
    pid = crm.prospect(BUYER)
    crm.run(
        "record_dossier",
        {
            "prospectId": pid,
            "research": encode(research()),
            "choices": {"need": "uncovered"},
        },
    )
    crm.ingest("m1", "Please send a quote.")
    crm.run(
        "record_prospecting",
        {
            "day": START.date().isoformat(),
            "market": "italy",
            "region": "Lazio",
            "prospectIds": [pid],
            "evidence": "Trade listings",
        },
    )
    crm.ingest("m2", "Delete my data.")
    crm.prospect(OTHER)
    store = Store(tmp_path)
    for revision, entry in enumerate(crm.ledger.values()):
        store.execute(revision, entry.command)
    for entry in crm.ledger.values():
        replay = store.execute(0, entry.command)
        assert replay.replayed and replay.result == entry.result
    snapshot = store.read()
    assert snapshot.revision == len(crm.ledger)
    assert snapshot.crm == crm.state == rebuild(snapshot.ledger.values())
    assert snapshot.crm.prospects[pid].dossier.research == research()
    assert snapshot.crm.prospects[pid].stage is Stage.REPLIED
    assert snapshot.crm.prospecting[0].prospect_ids == (pid,)
    assert is_suppressed(snapshot.crm, BUYER) == "opt_out"
    assert len(snapshot.crm.erasure_tasks) == 1


# Each text took several seconds when a search read it again for every match or line. It now takes
# a small part of one, so the limit leaves room for a slow computer.
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(".\n" * 6_000, id="lines-of-dots"),
        pytest.param("no " * 10_000, id="refusing-words"),
        pytest.param("non cancellate i miei dati " * 2_200, id="denied-erasures"),
        pytest.param("stop sending me pdfs " * 1_900, id="limited-stops"),
        pytest.param("\n" * 200_000, id="blank-lines"),
        pytest.param(" " * 100_000 + "\n" * 100_000, id="spaces-then-blank-lines"),
        pytest.param(("Am 1. Mai" + " schrieb" * 12 + " " * 300 + "\n") * 1_200, id="half-headers"),
        pytest.param(("\u3000" * 163 + "x\n") * 1_800, id="indented-lines"),
    ],
)
def test_a_long_message_is_read_in_linear_time(body):
    crm = Crm()
    start = time.process_time()
    crm.ingest("m1", body)
    assert time.process_time() - start < 2


@pytest.mark.parametrize(
    ("body", "category"),
    [
        pytest.param(
            "Non cancellate i miei dati, eliminate i miei recapiti.", "opt_out", id="new-clause"
        ),
        pytest.param(
            "Non cancellate i miei dati ed eliminate i miei recapiti doppi.", "reply", id="denied"
        ),
        pytest.param(
            "Do not contact me by phone or by fax, do not contact me by phone.",
            "opt_out",
            id="first-stop-is-full",
        ),
        pytest.param(
            "Do not contact me by phone, do not contact me by phone or by fax.",
            "opt_out",
            id="last-stop-is-full",
        ),
        pytest.param(
            "Do not contact me by phone, do not contact me before June.",
            "needs_review",
            id="two-limits",
        ),
        pytest.param("...\n***\n  Stop!\n", "opt_out", id="lines-of-marks"),
    ],
)
def test_several_requests_in_one_message(body, category):
    assert Crm().ingest("m1", body)["category"] == category
