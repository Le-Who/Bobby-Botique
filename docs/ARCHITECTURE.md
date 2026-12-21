# Architecture — GemAI Bot v2

Baseline review: checkout `f44541a7` on 2026-09-20. Runtime/error/shutdown corrections
were reviewed on 2026-10-23 against `25e25897` and the changes documented in the
[runtime audit](runtime-audit-2026-10-23.md). Later updates cover request cancellation,
state persistence, CI/deploy gates, sequential bounded TTS and
[direct speech requests](voice-and-tts.md). The 2026-10-25 audit additionally
checked startup supervision, state recovery, Reader rendering, Live leases,
2048 retry ownership and natal account generations. The 2026-10-28 changes add
bounded unfinished-update admission, versioned job ownership, Daily revision
guards and shared dashboard source snapshots. This describes implementation,
not a claim that a particular VPS or provider has been tested today.

## Conversation prompt budgeting

The context assembler estimates the UTF-8 token cost of each text part the typed request factory would send. Captions count if the factory sends them as text. Images remain binary: this is a **text** estimate, not the provider's billed multimodal token count. The minimum retained turn count and the current request can exceed a small configured budget; conversation history is not silently erased to meet it. Local and background summaries use a narrower text-only allowlist: references, opaque attachments, and unknown structured captions do not become narrative material.

Chat assembly counts the system instruction after memory retrieval and consent
checks. A superseded request leaves the newer turn's history untouched. When
trimming history, the assembler reserves the rendered preamble, up to 3N + 2
bytes for **each** summary slot at a positive limit of N estimated tokens, and
the acknowledgment.

Background summaries count the UTF-8 bytes of role labels, text and separating
newlines together. For a positive limit of N estimated tokens, the largest
permitted chunk is 3N + 2 bytes because the estimator rounds down. Long turns
split at code point boundaries. If the chunks exceed the call budget, the bot
keeps the local summary and skips external summarization. Empty input, a blank
reply or a provider error in any chunk also leaves the local summary in place.

## Runtime and request ownership

Python 3.14 runs PTB and Quart/Hypercorn in one async application lifecycle.
`bot.py` registers handlers, public command menus and scheduled jobs, initializes
storage, and drains owned work on shutdown. Failed database initialization stops
bootstrap. An unexpected Telegram or web-server task exit stops and awaits the
other owned services, then propagates failure so the process can be restarted.
Without `WEBHOOK_URL` it polls.
With it, the webhook path contains a derived hash rather than the bot token;
configured `WEBHOOK_SECRET_TOKEN` is validated by `app/webhook_security.py`
(1–256 ASCII letters/digits/underscore/hyphen) and checked with constant-time
comparison before accepting updates. Empty configuration disables that header guard.
`UserScopedUpdateProcessor` bounds concurrency and serializes stateful
user-scoped work. Stateless inline preview queries bypass the per-user lock so
long callbacks cannot make their Telegram query IDs expire before answering.
`app/webhook_dedupe.py` is distinct from message double-tap deduplication in
`app/middleware/dedup.py`.

Webhook admission ownership was updated on 2026-10-10. After PTB starts,
`bot.py` registers the route and uses `app/webhook_admission.py` to serialize
capacity checks, dedupe claims, origin registration and queue handoff. A caller
cancelled while waiting starts no claim. Once admission starts, its owned child
finishes before caller cancellation is restored and the lock is released.
Lifecycle cleanup closes admission before yielding, drains active admission and
then stops PTB. Redis deduplication distinguishes token-owned pending claims from
confirmed queue admissions. Pending, legacy and uncertain claims return retryable
503 responses; confirmed accepted duplicates return 200. Configured Redis failure
does not fall back to a local claim. The queue remains process-local: an accepted
marker proves handoff, without durable processing after process loss.
See the [dated verification report](webhook-admission-ownership-2026-10-10.md)
for tested scenarios and evidence limits.

`app/update_queue.py` keeps capacity until PTB calls `task_done()`: fetching an
update no longer frees admission while that update waits for a processor slot or
user lock. The local limit covers buffered plus fetched unfinished updates.
Distributed LLM admission shares one monotonic deadline across local and Redis
waiting. Redis TIME governs lease ownership; renewal cannot resurrect an expired
token. Lease loss cancels and drains the owner before releasing its local slot.
Initial Redis failure has an explicitly degraded process-local fallback; it does
not establish a cluster-wide concurrency guarantee.

Each acquisition owns its renewal task and release token. Exiting an inner
acquisition restores the enclosing request's scope, including when Redis is
unavailable for the inner call.

Required text/photo/edit/voice/draw/suggestion workers use bounded task admission. Capacity
rejection produces a visible overload result and retires the placeholder's
heartbeat and admission; optional typing/cleanup work remains best effort.
The stop callback checks the active owner, message/chat identity and pending
heartbeat before cancellation, rechecks ownership after network waits, and drains
the cancelled worker before changing its reply. A superseding request retains
its own admission and final output.

```text
Telegram update → bot.py / handlers → context + provider routing
                                      ↓ typed generation events
                            response_delivery → Telegram transport
                                      ↓
                              immutable outcome
```

## Navigation map

| Boundary | Sources and responsibility |
| --- | --- |
| Configuration | `app/config.py`: Pydantic BaseModel, explicit environment loading, model roles and hot reload; `app/repos/models_repo.py`: explicit catalog overrides |
| Commands and intent | `app/bot_commands.py`: public menu/help; `app/handlers/`: behavior; `app/intent_router.py`: deterministic weather/currency/crypto dispatch |
| Providers | `app/providers/router.py`: chat routing, keys and fallback. Interactive Gemini chat hedges up to two model lanes after a short delay; each lane retains its key race, and the first visible text wins. `stream_types.py`, `request_factory.py`, `typed_payloads.py`: typed contract and payload translation |
| Delivery | `app/response_delivery/`: coordination, presentation, progressive rendering, final outcome and action ownership |
| Speech | `app/voice_intent.py`: deterministic supplied-text selection versus generated voice replies; `app/handlers/msg_speech.py`: direct enqueue/clarification; `app/voice_engine.py`: bounded private queue, synthesis and voice delivery |
| Research | `app/core/agentic.py`, `app/search_services.py`, `app/search_jina.py`: bounded research/tool execution |
| Context | `app/context/`, `app/prompt_registry.py`: history, budgets, summaries and prompt templates |
| Documents | `app/documents/`, `app/document_processor.py`: extraction, chunking, persistence and Q&A |
| Inline boards | `app/handlers/board_handler.py` and `app/repos/boards_repo.py` bind the original card, collect each reply once and [render the current summary](adr/0008-telegram-interfaces-and-rendering.md). |
| Persistence | `app/database.py`: pool/lifecycle; `app/repos/`: domain queries; `app/db/`: migrations, validation, RLS and seed |
| State/concurrency | `app/state.py`: local state and DB persistence; `app/adapters/concurrency.py`: Redis/local semaphores; `app/utils/background_tasks.py`: tracked detached work |
| Daily products | `app/games/`: Crocodile, 2048, trivia and shared daily AI authoring; matching handlers/repositories own Telegram delivery and storage. `crocodile_daily_preferences.daily_game` stores a player's optional choice; the admin mode is the fallback. The scheduler prepares all three games, with a seven-day lookahead for the admin default and tomorrow for the others. |
| Daily preparation | `app/games/admin_jobs.py` and `app/web_daily_jobs.py`: typed managed jobs, preflight, progress and readiness calendar; `daily_preparation.py`: persisted readiness and read-only legacy ownership checks; `crocodile_daily.py`: automatic image quota and explicit admin bypass |
| Managed jobs | `app/queue_contracts.py`, `queue_runtime.py`, `queue_store.py`, `queue_lua.py`: typed admission/outcomes, local/Redis parity, atomic owner-fenced lifecycle, fixed workload lanes and bounded retention |
| Broadcast delivery | `app/broadcast_jobs.py`, `broadcast_delivery.py`, `repos/broadcast_jobs.py`, `web_broadcast_jobs.py`: bounded batch admission, recipient/privacy snapshots, attempt receipts, reconciliation without replaying sends and restricted retry; existing channel senders retain message construction |
| Astrology | `app/astro.py`, horoscope handlers, `app/tarot*.py`, `app/natal/`: horoscopes, tarot, natal calculation/reporting |
| Web surfaces | `app/web.py`: dashboard/admin; `app/web_miniapp.py`: Mini App APIs and live/game flows; `app/web_reader.py`, `app/web_natal.py`: long reads/reports |
| Observability | `app/observability/`: envelope, context, redaction, writer, lifecycle mappings, operational metrics and incident export; `app/utils/logging_config.py`: bootstrap/compatibility; `app/request_context.py`: adapter; `app/metrics.py`: product metrics; `app/prometheus.py`: runtime exporter |

Avoid static file-size/module-count maps: they drift without helping identify owners.

Broadcast journal transactions retry connection acquisition, `BEGIN` and local
administrator-context setup up to three times on transient connection loss or
database restart. Each attempt acquires a fresh pool lease with a ten-second
acquisition timeout; retry waits are 0.25 and 0.5 seconds. Once the caller enters
the transaction body, errors and uncertain commits propagate without replay.
The boundary snapshots asyncpg's native connection before a lost socket can
detach its pool proxy. Verified closure can normalize a native guard error;
live-connection interface errors and released-lease misuse stay fatal. Original
setup/body exceptions and owner cancellation survive transaction cleanup.
Caller-supplied connections retain their caller's transaction ownership. The
scheduled recovery adapter records `broadcast.recovery_deferred` on transient
storage failure and leaves reconciliation to the next tick. It reports no
recovered count for a partially completed failed pass. Schema/programming errors
and cancellation propagate normally.

## Provider latency

Legacy interactive requests have no application deadline for first text or for silence
between text chunks: `GenerationRequest.first_text_timeout_seconds` and
`stream_idle_timeout_seconds` are `None`. They remain owned until a provider outcome
or request-owner cancellation (including user stop, supersession and shutdown).
Independent SDK/HTTP transport failures still end an attempt and use the normal
key/model recovery path. Bounded workflows retain interface policy caps:

| Request context | First visible text cap | Inline completion cap |
| --- | --- | --- |
| Legacy interactive chat, any thinking level/model | No application deadline | — |
| Direct OpenAI Standard interactive chat | 20 s shared across key attempts | — |
| Direct OpenAI Flex chat or native quick search | 15 s shared across key attempts | — |
| Deferred retry, Flash low/off | 12 s | — |
| Deferred retry, Flash auto/medium | 20 s | — |
| Deferred retry, high or other model families | 30 s | — |
| Quick Search | 20 s | — |
| Inline text, any reasoning level | 6 s | 12 s |
| Inline with Search grounding | 10 s | 20 s |

Direct OpenAI uses `openai-direct/<model>` through the typed Responses adapter
and the official `AsyncOpenAI` SDK. Structured game output passes the Pydantic
class to the SDK's public streaming helper; the SDK owns strict JSON Schema
conversion and stream parsing. SDK retries are disabled so the application
retains one owner for key rotation and shared deadlines;
historical OpenRouter `openai/<model>` retains its original meaning. OpenAI
credentials rotate sequentially without paid key races. The reversible live
provider profile pins covered process routes for all users, preserving saved
user models and the original process policies for restoration. Background daily
preparation and specialized Gemini paths retain their own ownership. See the
[runtime controls guide](runtime-controls.md#провайдер-ответов-в-реальном-времени)
for the exact switch scope and configuration.

The process policy stores `service_tier` separately from the model ID. New OpenAI
profiles use Luna Flex without reasoning for ordinary chat and quick search,
and Terra Flex with low reasoning for the separate `chat.complex` process.
A local conservative classifier selects complex text requests without another
model call. OpenAI reasoning is administrator-owned: history-derived requests
without an explicit process override use the model default. Saved user thinking
remains available to Gemini, including the Gemini member of a mixed chain.
Typed internal administrator requests retain their explicit reasoning.
The initial profile uses Luna Standard without reasoning for inline and Crocodile
judgement and Standard for other OpenAI routes. Direct OpenAI process cards allow
administrators to choose Flex for a compatible model plan.
Saved 22-process profiles remain valid when the complex-chat route is added.
The `chat`, `chat.complex` and `search` Flex routes make one API attempt on the
primary model. An overload, timeout or transport failure before text preserves key
health and starts one Standard attempt on that model, with a fresh first-text
deadline, unchanged input/reasoning/search settings, and no repeated user admission.
The immutable process policy stays Flex; each attempt and the final route report their own
requested/actual tiers. Cancellation, failures after text and account/request
errors do not trigger this transition. Standard failure is terminal and offers
manual retry; neither tier starts another model or deferred job.
Other OpenAI processes run their configured tier and retain their operation deadlines.
For direct GPT-6 search, the shared
15-second budget includes native `web_search` before the first answer text.
Gateways, mixed plans and legacy models keep their separate Jina retrieval step.
SDK metadata and reasoning do not extend the model-text budget.
Requested and actual tiers remain separate in the route result and telemetry.

Google recommends low thinking for latency-sensitive chat and explains that
[3.8 Flash medium/high performs more reasoning](https://ai.google.dev/gemini-api/docs/whats-new-gemini-3.8).
These recommendations do not establish this deployment's latency distribution.
Provider load and transport failures remain separate causes of latency. Select a
measured reserve delay from workload/model/thinking/context
histograms when operational evidence is available.

Only the primary attempt may start a pair of keys. Later key rotations and model
fallbacks dispatch one key at a time. Where process policy permits a parallel
model fallback, it starts after three seconds with one key and never opens a key
race; another fallback model waits for the current reserve lane to finish. The
non-recovering primary model uses only its initial pair in that path. Recovering
Lite model lanes can immediately replace failed keys within their existing
live-slot limits: two for the primary and one for the reserve model. They do not
grow extra parallel key lanes, retaining at most three active calls across the
model race.
Without a parallel model fallback, the primary pair can add an exact-model
reserve after three seconds (one second for a direct inline request). Its lookup
and quota admission run in an owned task. Ordinary bounded routes add only one
reserve and retain single-key rotations afterward.

Caller-owned interactive plans consisting of 3.1/3.5 Flash-Lite models recover
before visible text. Without a parallel model race and with key races enabled,
a failed key starts the next reserve
immediately, while a silent request adds another reserve every three seconds.
Existing calls remain eligible. One preparation runs at a time; temporarily
unavailable reserve keys are rechecked without discarding pending providers.
Every dispatched call consumes the existing per-model budget of six attempts
per wave, so a serial Lite model can have at most six live calls. Failed quota
admission never dispatches an API call. Task identities are independent of key
positions, including preparation attempts that never obtained a key.

Inline handlers already race model completions, so their typed requests set
`allow_key_race=False`; each model dispatches one key at a time. This avoids
multiplying an outer model race by inner key races. These rules belong to each
request, with no shared limit across users or background jobs. Daily Tarot's
non-streaming path and explicit background model plans retain their sequential
retries and independent concurrency ownership.

The first visible text wins; all other lanes are cancelled and awaited. Router
deadlines leave key health unchanged; provider errors retain their dispositions.

Explicit sequential interactive chat plans keep their configured model order.
Waiting alone does not cancel a pending model or start the next model. A healthy
late response remains eligible. Recovering Lite plans use their current model's
key budget before advancing to the next configured model: one project's 503 does
not establish that every key is overloaded. Other sequential interactive plans
retain the overload shortcut after their initial race. Key-specific quota/auth
failures still rotate keys. Bounded route deadlines do not penalize a silent key;
cancellation cleanup is awaited before advancing.

If a Lite wave ends with a recoverable before-text failure, the logical request
waits 2, 4, 8, then at most 15 seconds and repeats its model plan. This also covers
provider rate-limit cooldowns, temporarily unavailable keys and mixed waves whose
last error belongs to another key. Per-user admission runs once per logical
request; each new provider attempt still reserves RPM/RPD normally. The request
stays cancellable throughout preparation, provider waits and backoff. Fatal
request errors, an explicit provider daily-quota error without a recoverable
sibling, and user admission rejection remain terminal. Local key unavailability
does not distinguish cooldown from exhausted local RPD, so it is rechecked without
dispatching a call until admission allows one. Once text is visible, recovery never starts
a second answer or concatenates outputs. Inline, search and deferred workloads
retain their existing bounded policies.

Winner key-health persistence runs in a separate request-owned task with a
one-second best-effort cap; it cannot hold the first visible delta. Other health
writes use the remaining first-text budget. Cancellation cleanup is awaited and
may extend completion past a bounded workflow's deadline. Inline silence is
limited to five seconds and other bounded workflows to ten; a stall preserves
partial delivery. Interactive streams keep waiting across quiet intervals.
SDK/HTTP transport timeouts still apply independently.

Inline queries return their selectable placeholders before generation. After
selection, a usable completed standby wins immediately, without the former
13-second primary grace period. Explicit process model plans keep their existing
selection authority. Explicit thinking `off` reaches the adapter; it maps to
`low` for 3.7/3.8 and `minimal` where supported, rather than omitting the setting
and accidentally enabling the API's default medium reasoning.

## Image preprocessing

Image preprocessing in `app/utils/image_utils.py` uses a lazy pool of at most two
spawned processes. Workers are reused across a burst and the pool is released
after 60 seconds without pending or running work. Compression, task-specific
dimensions, cache keys and the `bytes | None` result contract are unchanged.
A timeout or cancellation stops waiting; an already running compression continues,
and its actual completion starts the idle interval. A broken pool fails the current
request and is recreated for the next one. Shutdown is nonblocking; pending work
can be cancelled and running work finishes. Pool creation failure retains the
default thread-executor fallback. This limits worker count, not the submission
queue or the size of individual decoded images.

## Providers and model selection

Chat providers include Gemini, Opencode, OpenRouter and FreeTheAI. The provider
router is not a universal superclass/factory for every image, audio or game API.
Image providers, Gemini embeddings, TTS and Live Audio have specialized interfaces.
Direct recitation bypasses chat context assembly, intent classifiers and text
generation. Long direct sources retain their Telegram message IDs and enqueue
one job per full original message in source order. A verified small final tail
can join its predecessor; a notice identifies the shared audio reply. It preserves the selected text
until shared formatting cleanup. Contiguous collected sources are cleaned once
with character provenance across physical cuts; surviving text keeps its original
reply target and bypasses a second cleanup in the FIFO job. Gemini counts actual
input tokens on the selected TTS model, including explicit metadata material.
Hash-only receipts remain scoped to the source/job and avoid duplicate counting
after merge admission or key rotation. Audio output limits are enforced by the
API; explicit truncation can trigger subdivision. The engine synthesizes necessary pieces sequentially and combines their PCM into
one file per job. Explicit truncation can subdivide the same source within
bounded limits; partial jobs are never delivered. Key/model retries are
sequential; ElevenLabs splits only beyond its model's text limit. TTS has
independent RPM/RPD admission and does not inherit chat key racing. See
[runtime voice controls](runtime-controls.md#голосовые-сообщения-и-tts).
An explicit Crocodile text-model selection uses `google-genai` inside the game
boundary for both ordinary and daily games; auto mode retains its existing lanes.
See [Crocodile operations](pollinations-daily-croc.md).

The thinking classifier is a deterministic heuristic, after explicit user
settings and model defaults. Routing reasons are bounded diagnostic codes, not
model explanations. `scripts/evaluate_intent_routing.py` evaluates synthetic
RU/UK intent, negation, quoting, multi-intent and voice cases offline. Its report
separates false shortcuts, allowed fallback misses and explicit-setting violations;
it is not a measurement of real-user understanding or provider latency.

Agentic research is another specialized SDK boundary: `app/core/agentic.py`
executes Gemini tool iterations and final synthesis directly; `ai_search.py`
owns its model/key fallback. One `ResearchBudget` shares page admission, at most
three attempts and a deadline across the fallback chain. Async calls use the
remaining time, with a synthesis reserve of `min(15 seconds, timeout / 6)`.
Cancellation is cooperative and cleanup can take additional time. The token cap
controls admission rather than billing: an admitted call and final synthesis can
exceed it, and missing usage reserves 4,000 estimated tokens. Initial key lookup
and final Telegram delivery remain outside this budget.

`app/config.py` defines role defaults and ordered selectable lists. Unset/blank
`*_AVAILABLE_MODELS` uses defaults; `none` makes a selector intentionally empty.
Explicit v2 administrator overrides take precedence over the env baseline.
Internal role models need not appear in the user selector. An accepted model ID
does not prove account access, quota or current provider availability.

Typed failure dispositions distinguish another key, another model, retry later
and a terminal request error. A model-specific access denial can advance the
configured model chain; an invalid payload does not repeat the same request
through healthy keys. `KeyDisposition.UNCHANGED` preserves key health.

`imagen_provider.py` retains its historical filename/class but now uses Gemini
native image generation; old Imagen IDs are normalized compatibility inputs.
Pollinations generation is authenticated; no anonymous fallback is promised.

## Response delivery

A generation emits text deltas and one typed terminal event carrying completion,
failure/deferred state, usage, grounding and actual route. The coordinator owns
request cleanup; presentation prepares canonical versus displayed content; the
renderer owns progressive edits and final text/actions. Downstream handlers use
immutable receipts and must not overwrite the final keyboard.

Both completed and streamed answers require nonempty canonical content after
preparation. A footer or status alone cannot make an empty response successful.
Research history and speech use the delivered content. Speech replies target
the final Telegram message in the receipt. Placeholder cleanup uses the request
event or the pair of chat and message IDs because message IDs can repeat across chats.
Without a placeholder, the renderer sends directly. A reply to an incoming
message becomes editable after Telegram confirms the first send. A failed
timing measurement after a confirmed write cannot trigger another send.

Long content is checked after formatting/sanitization. Fallback order is Redis
Reader → **opt-in** Telegraph → Telegram split. Reader delivery succeeds only after
storage and displaying its action succeed. Reader cold-storage mirroring is also
gated by `TELEGRAPH_PUBLICATION_ENABLED=false` by default. Split actions attach to
the last message. See [ADR 0001](adr/0001-single-owner-ai-response-delivery.md).

Reader treats Markdown and table-of-contents entries as untrusted content.
Inline JavaScript values use Jinja's HTML-safe JSON serialization; rendered
Markdown links allow HTTP, HTTPS, mailto and relative destinations. Script-bearing
URL schemes are rendered as text instead of active links.

## State and background work

`UserState` is a process-local LRU with PostgreSQL-backed persisted fields, a local
request lock and debounced persistence. A failed initial read is propagated and
retried on the next access; it is not treated as an absent saved row. Document,
role and suggestion entry points hydrate before reading or mutating persisted fields. Failed or
cancelled ordinary writes retain a retry marker for the latest snapshot. The
debounce timer stays registered until its worker starts. If shutdown cancels a
queued worker before its first step, the final flush can still find the edit.
The final shutdown flush starts no further retries and reports failed saves.
Erasure retires an in-flight state object. A pending load rechecks that object
after acquiring its lock and after reading storage.
A separate per-state persistence lock
serializes snapshots and their writes, including database retries, so an older
write cannot overwrite a newer snapshot. Queued writes recheck account-erasure
invalidation after acquiring that lock. Account erasure acquires the same local
persistence lock before deleting data and holds it through post-commit state
invalidation. This orders an already-running SQL retry before deletion, so it
cannot repopulate a recreated account in the same process. Waiting for this lock
has a ten-second admission limit; failure leaves the account and state intact.
Once destructive work starts, its owned child drains commit acknowledgment and
local invalidation before caller cancellation is restored. An unknown commit
outcome invalidates the old local snapshot and propagates failure.
Active tasks and last-message references
are process-local. Redis holds selected caches, distributed semaphores, deferred
work and game state; it does not replicate all Python state. Multi-replica safety
must be evaluated per subsystem.

Canonical chat history has a separate persistence checkpoint on `ChatState`.
`update_user_chat` advances `_original_length`, `memory_epoch` and
`_has_persisted_chat` only after its transaction acknowledges success. A failed
or rejected save preserves the pending history suffix. An ambiguous commit
acknowledgment requires a durable reload before deciding whether to retry.

Detached work uses tracked submission/retry helpers. Direct request-owned tasks
are valid when all completion/cancellation paths await cleanup. Synchronous pure
transformations need not become async. Stdlib logging, structlog, warnings and
uncaught exceptions converge on one bounded NDJSON pipeline. Stable owner events
link ingress, provider attempts, immutable delivery outcomes, jobs and storage;
legacy strings retain the same envelope. See [logging operations](logging.md).

Shutdown stops producers and the deferred queue, drains accepted background
jobs and dependent writes under one deadline, then takes ownership of pending
state timers before awaiting the final state and private-memory writes. Polling and
webhook stop operations retain cancellation ownership. State timers submit to
the tracked task manager; capacity rejection retains their marker and retries
admission so final cleanup can still persist the latest state.

Reminder and scheduled-brief dispatch use durable source/slot claims and an attempt
journal (`repos/scheduled_deliveries.py`, migration 082). Accepted workers join the
shared task-manager drain. Source revision, privacy generation and renewable owner
identity fence each content attempt and source acknowledgment. Placeholder receipts
cannot acknowledge a complete AI reminder. Confirmed final receipts advance source
markers; uncertain effects remain quarantined. Known no-effect failures have bounded
backoff, including current claims whose private-data lease was temporarily
unavailable. The hourly brief checker recovers safe retries for the original UTC
day independently of initial preferred-hour admission. Cleanup drains before the
lease and claim are released. Optional research TTS retains its separate existing
queue ownership after text delivery settles.

Role and Tarot interactions have typed process-local owners for input, running work
and preview. Replacements invalidate predecessor effects before draining their
children. Modern role callbacks carry the preview identity and writes use the exact
privacy epoch. Tarot uses copied turn history and hydrates persisted state before
end/idle mutation. Ordinary request admission drains running interaction work before
effects; explicit context changes also invalidate completed previews. Model,
conversation, document and branch mutations use the canonical user lock. These
owners do not make arbitrary process state replica-safe.
Canvas prompt editing and role/conversation renaming also own their pending text
drafts. A shared input transition retires the preceding mode before asking for new
input. Exact-owner cleanup clears those drafts on replacement or reset without
discarding canvas settings or unrelated user data. Rename success requires a
confirmed repository update; failed writes retain the input stage for retry.
An entry intent is captured before asynchronous feedback or hydration and checked
again after each transition boundary. An older suspended entry cannot retire a
newer mode, and reset invalidates pending entries as well as installed owners.
Explicit retirement also clears persisted role inputs/previews when their runtime
owner is absent after restart. A cold state loads unrelated saved fields before
persisting that retirement, and later hydration cannot restore the retired input.

Mini App settings apply validated field patches after reloading under that same
user lock. Model/reasoning policy is revalidated against the prospective current
model, and durable rejection returns a conflict. Consent changes retain their
separate immediate write before waiting for ordinary chat work. Browser saves and
loads retain draft revisions, and a delete's undo window ends when transmission
starts. Inline boards serialize publication and closure per board inside one
process; database closed/snapshot guards do not establish Telegram edit ordering
between independent replicas.

The process memory monitor is shared by startup, dashboard statistics and
shutdown. Its periodic psutil sampling and the memory API sample in worker
threads so CPU measurement does not pause the Telegram/HTTP event loop.
Managed jobs use a versioned namespace and a typed `accepted|existing|rejected|unknown`
admission result. Redis admission uncertainty never falls back to a second local
enqueue. Status and command revisions live in the same store as the job; public
snapshots exclude payloads and recipient data. Automatic retry has a three-start
budget, a deadline and delayed backoff. Running cancellation remains
`cancel_requested` until the owner settles it. An uncertain external effect is
`unknown_delivery`, including interruption during delivery, and cannot be retried
automatically or through the ordinary manual retry action. Terminal metadata is
retained for 24 hours; eligible retry payloads for at most 15 minutes, still counted
against the byte cap. Deletion removes job aliases and retained payloads as well.
See [runtime controls](runtime-controls.md#переход-на-очередь-с-владением) for
lane limits, operator commands and the separately authorized legacy cutover.

Daily 2048 and Crocodile edits use content revisions and short database locks.
2048 rules freeze after the first start; a disabled puzzle cannot admit a new
session. Crocodile generation writes require the current generation token and
revision. A played puzzle retains its word, hints and existing image identity;
first-time optional art may still fill an empty slot. First start can use already
persisted text without waiting for optional image work. Trivia editors preserve
independent main/super drafts and publish against their submitted revision.
Tarot preparation uses per-date/language ownership; missing-only preparation and
explicit replacement are separate commands, and stale generation cannot overwrite
a newer owner's result. Provider work stays outside database transactions.

Tarot subscription delivery has a separate minute scheduler and uses the existing
broadcast queue/journal owner. It defaults off until explicitly enabled in runtime
settings. Due slots and replay reservations use the subscriber's IANA local date;
prepared text retains the existing Pacific reading-date convention. Missing
selected text waits for another scheduler tick before admission. Schedule changes,
local-date rollover and privacy invalidation fence queued sends. Confirmed receipts
advance the matching subscription marker; uncertain sends remain quarantined.

Daily Trivia submissions evaluate the selected answer and score against the
result's pinned question revision. Main and super-game writes share a consistent
main-row-first lock order inside a short transaction; a super completion updates
both result rows atomically. Repeated answers are idempotent, skipped/conflicting
answers are rejected, and the Mini App restores active progress with the same
question snapshot. Telegram result notifications run after the write commits.

Daily 2048 and daily/classic Crocodile recheck a guess or move's `pending_id` and
record its replay response under the same game mutation lock. Accepted actions
finish before socket cancellation releases that lock. Classic result broadcast
and bounded finalization also remain owned through cancellation; terminal replay
is restored after finalization clears the game cache. Daily result messages and
the optional thermometer update remain best effort and join shared background
task drain. Cancellation cannot restart their coalesced refresh work. Thermometer
updates reload an active game under mutation ownership; finalization retires the
local refresh before publishing the terminal card.
This is bounded runtime replay, not database-backed exactly-once delivery across
process crashes or an unavailable Redis cache. Redis mutation leases renew with
unique tokens and retain accepted children through cancellation. Configured Redis
errors fail closed; classic game cache/runtime writes check the token atomically.
Daily Crocodile and 2048 database writes compare expected progress before saving,
and conflicts request a client reload. That comparison does not atomically share a
fence with a Redis lease for a database command already in flight. Client
elapsed-time correction in 2048 remains
supported; the speed score therefore still trusts that client input.

## Long-term memory

Private LTM is in `app/repos/memory*.py`, with pgvector `halfvec(768)`, hybrid
retrieval, graph traversal, tiered context and source-aware feedback. Query
thresholds, models and budgets belong to code, not an undated latency promise.

Consent epochs and renewable database leases prevent stale private-data work
from surviving revocation. Group messages are not implicitly captured into
private LTM. Deletion, expiry and retrieval use live tenant-scoped provenance.

One graph recall reuses its successfully prepared query embedding for vector
and graph search. Reuse is limited to that recall's owning task, user, consent
epoch, text, key, model and dimensionality; it is cleared on success, failure or
cancellation. Failed, malformed or non-finite vectors are not retained, so a graph
retry can still recover after unsuccessful vector preparation. Durable consent
checks remain in place before graph preparation and inside read transactions.

Extraction and consolidation prepare provider results/embeddings before a
caller-owned transaction. `memory_graph_writer.write_graph` receives that
connection and an immutable plan with durable source IDs. Source rows, graph
mutations, normalized `memory_edge_sources`, compatibility snapshots and source
markers commit or roll back together. The writer does not acquire a hidden pool
connection or perform network I/O. See [ADR 0002](adr/0002-provenance-safe-memory-graph-writes.md).

## Database lifecycle and privacy limits

The process shares an in-flight pool opening, including its failure, across
concurrent callers. A later call can retry. Closure waits for opening to settle.
If the opening caller is cancelled, a waiting caller can retry unless a close
completed while it waited. A fresh request after closure can open a new pool.
Health checks and query retries compare the failed pool with the current one
before reconnecting, so a late failure cannot replace a newer connection pool.
Closing the pool also ends retries already waiting in backoff. A health check
that spans a close reports failure even if the old pool answered successfully.

`scripts/migrations/*.sql` is discovered by the shared strict manifest validator.
Versions must be unique; filenames, nonempty SQL and UTF-8 are checked.
The complete ordered chain, not migration 000 alone, defines the current schema.
The standalone runner and startup stop on migration failure; startup additionally
validates runtime tables/columns and provisions RLS.

`scripts/migrate.py --check` checks pending versions, not every schema invariant
or migration checksum, and can create `schema_migrations`. Do not describe it as
a strictly read-only complete drift audit.

Current startup uses one `DATABASE_URL` for migrations and runtime. Superusers,
BYPASSRLS roles and ordinary table owners can bypass enabled RLS. Application
tenant scoping and consent checks remain necessary; a separate migrator/runtime
role deployment is not automatically supplied by this code.

Keys use Fernet derived from `ADMIN_SECRET`. Mini App initData, dashboard sessions,
webhooks and game/Live WebSockets have separate guards; rate limits and circuit
breakers are resilience controls, not a substitute for authentication.
Public Telegraph copies and shared report links require their own privacy handling.

Live Audio bounds the whole setup/session workload to 30 minutes. Its Redis lease
lasts 31 minutes and carries a unique owner token; cleanup compares ownership
before deleting the key and awaits the bounded release even during cancellation.
Without Redis, the existing active-session set is process-local.

Natal work captures the account's durable generation before queueing or collecting
report input. Report generation and final Telegram delivery use the existing
private-data lease with `require_ltm=False`; natal use does not enable or require
long-term memory. Account erasure can invalidate and drain that work, and an old
queued report cannot adopt a recreated account's generation. The service also
guards direct callers, including the explicitly invoked smoke tool.

## Build, CI and deployment

`pyproject.toml` requires Python `>=3.14,<3.15` and uv `>=0.13.5`. `uv.lock` fixes
the dependency graph. CI and the production Dockerfile install uv 0.13.5. The
production Dockerfile uses a digest-pinned Python 3.14 slim image, locked non-dev
dependencies, ffmpeg, and a non-root application user.

`.github/workflows/ci.yml` defines the required lint/format/documentation, Mypy,
unit/E2E, serial PostgreSQL/Redis integration, Chromium and offline production
container checks. Independent jobs run in parallel, dependencies use a
lockfile-keyed uv cache, and CI/deploy image builds share a BuildKit cache.
Unit/E2E excludes browser-marked tests, which the Chromium suite requires.
The weekly dependency frontier audit resolves candidate graphs outside CI and
tracks actionable findings in a GitHub issue. Dependabot proposes dependency
pull requests on its own schedule. The issue and the pull requests use the same
manifest and lockfile. [Dependency maintenance](../README.md#dependency-maintenance)

`ci-advisory.yml` runs on the same pushes and PRs and retains production
dependency audit/SBOM/license evidence and private-stack validation. Advisory
failures remain visible without delaying
or blocking application deployment; inventories are uploaded even if the audit
fails. Both CI workflows cancel superseded runs. Deployment serializes transitions
with `cancel-in-progress: false`, accepts successful CI only from a same-repository
push to `vps_testai`, and verifies the source SHA against the current branch tip
before checkout and again before preparing SSH secrets. It builds that exact SHA
and runs migration and health gates. Dependency-only rollback has a restricted
eligibility check; it is not a general code/schema rollback or proof of functional
provider correctness.

The advisory workflow validates the pinned private log-search stack and starts it
to check Grafana health/authentication and Alloy/Loki readiness. Deployment
recreates that independent stack on configuration changes, waits for health, verifies the same
endpoints and synchronizes Grafana's admin password with the persisted secret
before replacing the bot. Health/auth probes are distinct from ingestion:
the CI observability job additionally sends synthetic Docker stdout events
through Alloy/Loki and checks cardinality, filtering, privacy and query limits
through the authenticated Grafana datasource proxy. These disposable-stack
checks do not establish ingestion on a deployed VPS.

The VPS workflow defines `tg-api`, `tg-bot` and `tg-media-cleanup`; PostgreSQL is
supplied separately. Redis has an independent lifecycle in the owned
`gemaibot-redis` stack, with a private network, persistent volume, local bounded
backups and minute monitoring. Bot deploys preserve that Redis container and
verify its migration identity before using the VPS-owned connection file; see
[Redis operations](../ops/redis/README.md). The root Compose file is a legacy single-bot local
alternative, not this production stack. The separate log-search project and its
privacy/retention boundaries are in [the runbook](../ops/observability/README.md).
See [README operations](../README.md#run)
and [dependency maintenance](../README.md#dependency-maintenance).

For exact commands, test-service safety and local hook installation, use
[CONTRIBUTING.md](../CONTRIBUTING.md). Historical pass counts are not current CI evidence.
