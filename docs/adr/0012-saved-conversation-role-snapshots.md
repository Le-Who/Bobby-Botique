# 0012 – Save a conversation and its role as one owner-scoped snapshot

Status: proposed; no deployment or backfill is implied.

## Why a stored value is needed

The bot's built-in registry uses string keys. The saved numeric role ID refers to a row in the global or per-user catalog. A newly migrated database has no global catalog rows. The /save command passed a registry key such as teacher to an INTEGER parameter and saved nothing. With unregistered instructions A and B, the old writer stored identical role metadata and turns: after changing chats a reader could not tell A from B. Do not invent a numeric ID, store instructions in the conversation summary, publish a private instruction into a shared role catalog, or silently discard it.

## Storage and read contract

Migration 084 adds one nullable JSONB column on the existing owner-scoped conversation row. SQL NULL means capture was not available, not that no role was active. Old numeric references resolve against the current global or same owner's personal catalog. Old missing references continue to leave the active instruction untouched. Old rows are not backfilled.

New command saves carry a version-one object with the exact prompt, display title, and an optional built-in registry key. The prompt may be null, an empty string, custom text or a built-in with an added suffix. An exact built-in wins over an equal personal role; an owned personal match wins over a built-in merely contained in the text. Duplicate personal prompts choose the latest by creation time, then ID. A newly saved personal role retains its true numeric reference: an existing role restores the current edited definition; if it is gone, restore the captured instruction and title. Built-ins, composites and freeform instructions restore the captured literal even if the registry later changes. An explicitly inactive new role clears a later active role; this is intentionally different from an unknown legacy record. Unknown snapshot versions fail before any active turns are replaced. The complete owner privacy export includes saved role context; raw prompts are not logged and no grants are added.

## Consistency

The save API owns a fresh pooled connection and its top-level repeatable-read transaction; it does not accept a caller transaction. The account, active role, bounded title seed, and header/transcript copy come from that committed snapshot. Uncommitted writes on another connection are not saved, and rolling that caller back does not undo a successful independent save. It uses the existing database procedure to copy eligible turns, not a second independently implemented filter. The owning chat row is held against conflicting updates during capture. New messages committed after the snapshot belong to a later save. Existing importers with an explicit numeric role retain legacy reference semantics. Restoring an owned, validated archive initializes an absent active chat in the same transaction and checks privacy again if another initializer won the insert. A foreign or unreadable archive never initializes a chat. Scope belongs to the transaction, not the connection pool. Failed commits are not acknowledged as success; an ambiguous lost commit acknowledgement yields an error without automatic re-submission.

### Compressed conversation history

The active `chats.context_summary` belongs to the same topic as its turns. Save copies it directly inside PostgreSQL, in that same snapshot, to the existing private `conversations.summary` field. A missing or uninitialized chat has no captured summary. Switch replaces the active summary alongside the turns, including a stored empty string or SQL NULL; it never borrows from the topic being left. This is historical context, not a system instruction. The owner can export or delete it with that archive. No schema change or historical backfill is required. Older workers cannot provide this guarantee; drain them before advertising it.

## Rollout and rollback

1. Back up using the normal database process. Rehearse on a throwaway clone; run the numbered migration runner, check mode, native save/restore contracts and commit/error tests. No production service is needed for qualification.
2. Apply the additive migration before the application expects the new column. No UPDATE or historical backfill is necessary. The nullable column addition is normally metadata-only, but PostgreSQL still requires a short table lock; use the deployment lock-timeout policy.
3. Prevent old and new instances from handling /save, /switch and saved-chat buttons during the switch, or deploy read support everywhere before enabling writers. Old readers do not know how to restore a new captured instruction. Test a built-in, an empty role, a deleted personal role and an owned archive through the new readers.
4. Before new snapshots exist, an uncommitted schema transaction can roll back normally. After writes, keep the column and data: do not drop the column as an application rollback. If reverting the application, suspend saved-chat writes and restores until a compatible reader is running. Historical SQL NULLs remain unknown; never reconstruct old instructions from current settings.

The old path deserialized the same history three times for an untitled save, twice with a title. Here, no full transcript goes to Python; eligible messages still need copying in PostgreSQL, so archive creation is not constant time.
