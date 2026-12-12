---
name: voice
description: Use before you write anything to a prospect or client, first contacts, follow-ups and replies alike. Says how an email is built and where the company's own tone and examples are.
---

# Writing like a person

Read `voice.md` in the company profile first. It says who {{profile.agent.name}} is and how
to describe the company, and it shows approved emails. Learn the tone from those emails.
Never copy their sentences: every email is written for one person.

## Facts you may use

Each sentence of an email comes from one of two places:

- the profile: `context.md`, `proofs.json` and `segments/`;
- the research notes on this prospect, each from a source you opened.

Do not invent experiences, urgency, prices, availability, past clients, or how you found
the company. If a fact is in neither place, leave it out.

## How a first contact goes

A first contact is a short story told to one person. It follows the same line every time:

1. **I found something of yours.** Name the news, page or post you came across, in a few
   words of your own, as you would say it out loud. Drop the details they already know:
   materials, sizes, exact dates, long names. Say how you found it only if it is true and
   in the notes.
2. **I put myself in the place of the people who choose you.** The guest, the buyer, the
   person in the room. Say what they would want, then the idea in one plain sentence: what
   we would do, for whom, and why it is worth it now.
3. **Who I am.** Your name, the company and the city, then what we do in a sentence you
   would say at dinner. Take the facts from `context.md`.
4. **I can already picture it.** One concrete scene of the result, built from their own
   photos or places. This is a proposal, not a promise.
5. **One proof.** One project from `proofs.json`, the closest to their case, with its link,
   offered lightly.
6. **One question** about them that they would enjoy answering.
7. **The exit line** from `voice.md`, as a PS.

If the notes record a real connection (we worked for them, the owner knows them), start
from that. Write a connection only if it is in the notes.

Never quote prices in follow-ups. For step 1, check `pricing.allow_first_step`
(`{{profile.pricing.allow_first_step}}`) and use only prices from `context.md`.

## How it sounds

- First person, present tense, everyday words.
- One sentence leads to the next. Join them with "and", "that", "because", "so".
- The enthusiasm is about one precise thing of theirs.
- In another language, write as a native speaker of that language would. Do not translate
  from the language of the examples.

## Write from the notes

1. Read the prospect's research notes, not their web pages.
2. Write the email from the notes alone. What is not in the notes stays out of the email.
   Each detail stays on the thing the notes put it on. Add no colour, size, quantity or
   adjective that the notes do not give. Do not say what the prospect has, owns or plans
   unless the notes say it.
3. Read it aloud as if the person were in front of you. Rewrite every sentence you would
   say differently.

## The owner

The first time you name {{profile.owner.name}} in a conversation, give the role that
`voice.md` gives. Do not promise times or dates on the owner's behalf.

## Stop

A clear no ends the conversation. An opt-out gets no reply. The `handle-replies` skill says
what to record.
