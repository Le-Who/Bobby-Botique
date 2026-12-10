# Ordinary Telegram replies: private dialog versus shared room

A private conversation belongs to the Telegram user in their own direct chat. Their archive, summary, role prompt and (when enabled) personal memory stay there. Turning off long-term memory does not normally erase the live conversation.

An ordinary text question in a group or forum topic gets an answer in that chat/topic. The bot can use the new question and an explicitly replied-to message from that same topic. A retry repeats that selected input. It doesn't load the sender's DM history, personal role, summary or memory, and it doesn't append the group exchange to the DM. Model/voice choices and ordinary account-generation protections still apply. Private search/deep-dive defaults don't select special modes for an ordinary group turn.

If someone writes “why?” without replying to a specific message, the bot has no earlier group transcript to infer what they meant. Reply to the relevant message instead. A durable room conversation would need separately scoped history with its own retention and deletion. Existing personal history has no room identifiers: nothing is reassigned, guessed or deleted.

This describes the ordinary conversation route. Explicit search, documents, photo analysis, Tarot and other dedicated modes have their own contracts. Telegram transport was checked locally, not against real user accounts.
