# Ember AI

Ember AI is a Claude plugin that runs cold email outbound from start to finish. It reads replies, sends approved emails, brings in leads, scores them, researches each company, writes and checks the emails, and reports. A person approves what goes out.

Status: early version. The rules engine has 60 automated tests, and the send, reply and answer loop has run through real Gmail to a test inbox. Sending to real prospects and pulling leads from Clay are not proven yet.

## Install

In Claude Code, run these two commands:

```
/plugin marketplace add ShivainVerma/ember-ai
/plugin install ember-ai@ember
```

Then connect Gmail in Claude (the Gmail connector, or Gmail through Zapier) and run `/ember-ai:setup`.

## What decides what

- **Claude** does the research, writing and reading of replies.
- **The rules engine** (`scripts/ember.py`) does everything that must not depend on judgement: scoring, duplicates, the do-not-contact list, send limits, a mail server check through Google's public DNS API, and the record of what happened.
- **You** approve each batch by typing `/ember-ai:approve`. Ember AI answers replies itself, up to two times per person, then hands the conversation to you.

## Commands

- `/ember-ai:setup` adds a client.
- `/ember-ai:run` does the daily work.
- `/ember-ai:approve <client> <batch>` lets a batch go out.
- `/ember-ai:status` shows the numbers.

A batch keeps its ID until you approve it, so an approve command never goes stale.

## Safety rules

Every new client starts in test mode, where all email goes to one inbox you own. Nothing sends without approval. An opt-out stops all email to that person for good. Nobody gets a follow-up after replying. No email is handed out twice. A send to any address outside the plan pauses the client. Hard limit of 50 emails a day, working days only. A bounced address is never tried again. Follow-ups keep their gap from the day the last email really went out.

Run the tests with `python3 tests/test_ember.py`.

Keep your workspace folder private. It holds your leads.
