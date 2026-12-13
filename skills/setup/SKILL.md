---
name: setup
description: Set up a new client in Ember AI. Use when the owner wants to add a client, describe who a client sells to, or start Ember AI for the first time.
---

# Set up a client

The engine is: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ember.py" --home "${user_config.workspace}" --client <client-slug> <command>`. Call it EMBER below.

1. Ask the owner, in one message: what the client sells, who buys it, one real result if they have one, a free offer, the sender's name, and a test inbox address they own.
2. Write `<workspace>/<client-slug>/brief.md` with those answers and nothing invented. If there is no real result, write "No result to quote".
3. Write a config file with: `name`, `sender`, `test_inbox`, `daily_limit` (50 or less), `min_score` (35), and `icp` containing `buyer_titles`, `manager_words`, `never`, `best_size` [low, high], `ok_size` [low, high], `industries`, `countries`.
4. Run `EMBER init --config <file>`. New clients always start in test mode, where every email goes only to the test inbox.
5. Confirm what was saved. Tell the owner to run `/ember-ai:run` next.

Never set mode to live yourself. Going live is the owner's decision and is made by editing config.json by hand.
