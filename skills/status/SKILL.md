---
name: status
description: Show how an Ember AI client is doing. Use when the owner asks for status, numbers, a report, or what needs them today.
---

Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ember.py" --home "${user_config.workspace}" --client <client-slug> report` and answer from those numbers only. Say whether the client is in test or live mode, and whether sending is paused. Put the weekday beside each date. List every batch in `waiting_batches` with its approve command. If `stuck_mid_send` or `stuck_mid_answer` is above 0, say so. Use `lead --lead N` for one lead's full history.
