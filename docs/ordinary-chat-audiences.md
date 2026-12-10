# Ordinary Telegram replies: private dialog versus shared room

A private conversation belongs to the Telegram user in their own direct chat. Their archive, summary, role prompt and (when enabled) personal memory stay there. Turning off long-term memory does not normally erase the live conversation.

An ordinary text question in a group or forum topic gets an answer in that chat/topic. The bot can use the new question and an explicitly replied-to message from that same topic. A retry repeats that selected input. It doesn't load the sender's DM history, personal role, summary or memory, and it doesn't append the group exchange to the DM. Model/voice choices and ordinary account-generation protections still apply. Private search/deep-dive defaults don't select special modes for an ordinary group turn.

If someone writes “why?” without replying to a specific message, the bot has no earlier group transcript to infer what they meant. Reply to the relevant message instead. A durable room conversation would need separately scoped history with its own retention and deletion. Existing personal history has no room identifiers: nothing is reassigned, guessed or deleted.

A short voice message automatically routed to ordinary chat uses the same boundary. In a group, a spoken reply to a text message may use the selected local quote without loading a private chat. Asking for the transcript alone shows it in the group, without saving it to the sender’s DM history or private memory.

This describes the ordinary conversation route. Explicit search, documents, photo analysis, Tarot and other dedicated modes have their own contracts. Telegram transport was checked locally, not against real user accounts.

An interrupted ordinary group answer can be continued by its author in the same topic from its latest response button. While that turn is still in memory, the bot reuses the author's original input (including an explicitly selected local quote) and what it already delivered for the turn. A second continuation keeps both earlier segments; Retry instead starts the original question again. This is not a group transcript. Restart, supersession, a changed data generation or more than 32,768 characters of interrupted output invalidate continuation; the user can resend the original question. Nothing is copied from the owner's DM.

Renaming a saved conversation or a custom role consumes the next text only in the chat and topic where its rename menu was opened. An ordinary question elsewhere stays a question; the open menu still accepts the intended title. Cancel belongs to the specific open menu. This does not change the explicit `/rename <id> <title>` command.
