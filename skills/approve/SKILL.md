---
name: approve
description: The owner approves a batch of emails so they can be sent.
disable-model-invocation: true
argument-hint: "[client-slug] [batch-id]"
---

The owner typed this command, so this is their approval for the batch named in: $ARGUMENTS

If the client or batch is missing, ask for it. Otherwise run:

`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ember.py" --home "${user_config.workspace}" --client <client-slug> approve --batch <batch-id>`

Report how many leads were approved and when the first emails go out. To drop one lead first, run `reject --lead N --reason "<why>"` with the same engine. To have one rewritten instead, run `reopen --lead N --reason "<why>"` and it comes back in a new batch after the next run.
