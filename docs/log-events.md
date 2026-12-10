# Observability event catalog — schema v1

Event names and required correlation fields below are stable machine-facing
contracts. Optional fields may be added without changing `schema_version`.
Owners emit exactly one semantic terminal for controlled completion; a process
kill can leave a start without a terminal, which means `unknown`.

For OpenRouter, FreeTheAI and Opencode's own adapter error/validation and
compatibility API events, search `key_fingerprint` (16 hex digits) or `error_id`.
These events carry no credential suffix. The router attempt/selection events
and other providers still use their existing contracts.

| Events | Owner | Required domain fields | Terminal outcomes / meaning | Privacy |
| --- | --- | --- | --- | --- |
| `logging.configured`, `logging.invalid_configuration`, `logging.configuration_conflict` | logging bootstrap | queue limits or invalid/conflicting parameter names | startup configuration evidence | metadata |
| `logging.loss_summary`, `logging.file_sink_unavailable`, `logging.sink_failed`, `logging.sink_recovered`, `logging.format_failed` | bounded writer/bootstrap | drop/write-failure count, sink/phase/error type, recovery window | evidence is incomplete/degraded; formatter failures discard the raw record and all-sink recovery reports uncertain deliveries | metadata |
| `diagnostic.enabled`, `diagnostic.expired` | diagnostic policy | incident ID, subsystem, selector presence, deadline | bounded preview policy activated or automatically expired | no content |
| `process.uncaught_exception`, `thread.uncaught_exception`, `asyncio.unhandled_exception` | lifecycle hooks | operation, error ID; thread/future type when known | unowned exception reached a runtime boundary | raw exception message suppressed |
| `telegram.update_started`, `telegram.update_finished` | update processor | request/update kind; outcome, duration on finish | `succeeded`, `failed`, `cancelled`, `rejected` | actor IDs allowed; content policy applies |
| `telegram.chat_action_rate_limited`, `telegram.chat_action_skipped` | progress indicator sender | chat/action; delay seconds for flood wait, reason code for other expected failures | cosmetic attempt skipped; flood wait pauses further indicators without replay or admin alert | metadata only; no raw exception message |
| `telegram.ingress_wait_finished` | PTB admission/processing boundary | duration of admitted update waiting before processing | separate ingress duration, not another logical request | no update body |
| `request.accepted`, `request.api_attempt`, `request.stage_finished`, `request.finished` | owned logical request observation | workload, generation flag, stage/duration, terminal outcome | once per owned request; preserves partial/rejected/deferred; detached children do not finish the parent | bounded metric labels, no text or history |
| `telegram.message_received`, `telegram.message_edited`, `telegram.inline_query_received`, `telegram.handler_failed`, `telegram.handler_finished` | authenticated handlers/decorators | handler/update kind, admission/auth facts, duration/outcome | handler lifecycle below the update owner; not a second update terminal | authorized chat text is bounded/scrubbed in the protected stream; sensitive commands stay metadata-only |
| `websocket.session_started`, `websocket.authenticated`, `websocket.session_failed`, `websocket.session_finished` | Mini App WebSocket hooks | endpoint, server request/trace, authenticated actor, duration/outcome | one framework-owned scope and terminal per socket; teardown restores context | no initData/query payload |
| `http.request_started`, `http.request_finished`, `http.request_failed` | web ingress | method, route, server request ID; status/outcome/duration | HTTP owner terminal and exception evidence | no raw headers/query/body |
| `provider.key_selected`, `provider.key_answered` | compatibility router | provider, model, `key_suffix`, `key_fingerprint` | selected/answered key evidence | credential suffix + fingerprint |
| `provider.attempt_started`, `provider.first_text`, `provider.call_failed`, `provider.attempt_failed`, `provider.attempt_finished` | typed chat router | attempt/provider/requested+actual model/key identity; requested/actual OpenAI service tier when known; outcome/duration | `succeeded`, `failed`, `deferred`, `cancelled`; caught adapter exceptions receive an error ID before typed conversion; missing actual tier is not inferred from requested tier | no prompt/body; diagnostic scrubbed |
| `provider.quota_rejected` | Gemini adapter | model/status/reason, structured-or-unspecified quota evidence, allowlisted metric/id/model/location/limit, retry-after seconds and safe key identity | one metadata diagnostic for a Google HTTP 429; not another attempt terminal and not proof of daily exhaustion | no error body, description, project ID or full credential |
| `chat.route_selected` | ordinary chat handler | process/model, complexity decision/reason, policy revision and reasoning override | one local route decision before the provider request; no classifier API call | no message, history or private-memory content |
| `provider.race_hedge_started`, `provider.race_timed_out` | typed chat router | race/model identity; attempt number + active attempt count + `reason_code` on reserve dispatch, reason + timeout seconds on bounded deadline; `route_timeout_seconds` records the route cap | reserves keep originals eligible; recovering serial Lite chats can add successive single-key reserves within the six-call wave budget; other routes retain one reserve; bounded workflows can expire without changing key health | metadata only; no prompt/body/credential |
| `provider.recovery_scheduled` | logical typed chat router | model, `recovery_round`, `retry_delay_seconds`, `reason_code` | caller-owned Lite request repeats a recoverable before-text wave after capped backoff; no logical failure is delivered between waves; user admission is not repeated | metadata only; no prompt/body/credential |
| `provider.service_tier_fallback` | logical typed chat router | model/workload, requested `flex`, fallback `default`, reason code and upstream error ID when present | a before-text Flex overload/timeout/network failure starts one Standard attempt on the same model with a fresh deadline; one logical delivery and no repeated admission | metadata only; no prompt/body/credential |
| `provider.response_failed` | direct OpenAI adapter | model, requested/actual tier, HTTP status when present, mapped reason, allowlisted native error code, failure phase and safe key identity | records an API-reported failure before typed conversion; unknown native codes become `unclassified`; not another attempt terminal | no provider message/body or arbitrary error code |
| `provider.local_validation_finished` | OpenAI-compatible adapter | provider/model/key identity, validation code, `transport_started=false` | invalid local payload rejected before HTTP | full key forbidden; suffix/fingerprint required |
| `provider.race_outcome` | model/key race owner | actual model, workload, race kind/outcome | winner, cancellation before text or late loser; independent of logical request terminal | bounded model/workload labels |
| `provider.http_error`, `provider.response_invalid`, `provider.key_rotation_failed`, `provider.model_capability_check` | provider adapters/router | provider/model/key identity/status or validation reason | bounded HTTP/shape/selection evidence used to explain a terminal | no response body |
| `api.request_started`, `api.request_finished`, `api.request_failed` | API compatibility facade | attempt/provider/endpoint/model/key identity; duration/outcome | one real SDK/HTTP attempt | endpoint is logical, not credential URL |
| `workload.attempt_started`, `workload.attempt_failed`, `workload.attempt_finished` | specialized adapters | attempt/workload/provider/model/key identity/origin | image, audio, TTS, STT, embeddings, memory and research direct calls | sizes/counts only; last-four key suffix required |
| `delivery.started`, `delivery.edit_failed`, `delivery.recovery_decision`, `delivery.error_notification_failed`, `delivery.transport_failed`, `delivery.finished` | response-delivery facade | delivery ID/kind; generation+delivery status, receipt IDs, recovery action, duration; requested/actual OpenAI tier from the route | `complete`, `partial`, `failed`, `deferred`, `cancelled` as mapped from immutable outcome | no publication URL |
| `job.enqueued`, `job.started`, `job.retry_scheduled`, `job.finished`, `job.cancelled`, `job.capacity_rejected` | persistent queue/background task manager | task/execution/operation/lane; actual starts, queue wait/duration, business outcome and retry disposition | confirmed success differs from unconfirmed settlement; uncertain effects remain unknown, not cancelled/succeeded | portable trace only, allowlisted summary, no private payload |
| `admin.queue_command` | authenticated controls command boundary | configured admin reference, action, job/lane, previous/new revision, reason | confirmed command or unknown acknowledgment; cancel request differs from completed cancellation | no payload or recipient data |
| `database.operation_started`, `database.retry_scheduled`, `database.operation_failed`, `database.operation_finished` | database manager | operation ID/name, statement kind+fingerprint; pool/query/total duration | `succeeded` or `failed`; never SQL/params | metadata |
| `broadcast.transaction_retry_scheduled` | broadcast journal repository | attempt, next attempt, error type | fresh connection lease after failed acquisition/BEGIN/context setup; never retries an entered transaction or uncertain commit | metadata; no SQL/recipient data |
| `broadcast.recovery_deferred` | scheduled broadcast reconciliation adapter | reason code, error ID and exception type/stack | transient database failure leaves reconciliation to the next scheduler tick; no delivery replay or invented partial-success count | redacted exception metadata |
| `cache.lookup_finished`, `cache.write_finished`, `cache.backend_retry_scheduled`, `cache.backend_operation_failed`, `cache.backend_operation_finished` | cache adapter | namespace/layer/backend/outcome; bounded key fingerprint | hit/miss/fallback/error | no cache value/full key |
| `concurrency.acquire_finished`, `concurrency.released` | semaphore adapter | semaphore/mode/wait or hold duration/outcome | acquired/rejected and release evidence | metadata |
| `state.hydration_finished`, `state.hydration_failed`, `state.persistence_finished`, `state.persistence_failed`, `state.persistence_coalesced` | process state | actor ID, outcome/duration/debounce | DB hydration/write and coalescing | no state payload |
| `context.assembly_finished` | context assembler | turn counts, token budgets, truncation/summary strategy, audit hash | assembled provider context | no messages/system prompt |
| `memory.graph_write_started`, `memory.graph_write_failed`, `memory.graph_write_finished`, `memory.graph_write_committed` | graph writer + transaction owner | source/node/edge counts; `applied` versus `committed` | writer never claims commit; transaction owner does | no facts/vectors/predicates |
| `memory.consolidation_finished`, `memory.consolidation_failed`, `memory.extraction_retry_scheduled` | memory workflows | source/fact/node/edge counts, consent epoch/reason | committed/skipped/failed | no memory content |
| `research.iteration_started`, `research.tool_started`, `research.tool_input`, `research.tool_denied`, `research.tool_failed`, `research.tool_finished`, `research.page_truncated` | agentic research | iteration/tool-call/tool name/budget/count/reason | logical tool execution, not per-token noise | host and counts only; no query/page text |
| `research.url_deduplicated` | agentic research | safe host and URL fingerprint | duplicate URL suppressed | no full URL |
| `research.budget_finished` | research handler | attempts/pages, known/reserved tokens, unknown usage calls, reason | once at exit from the bounded fallback-chain, including cancellation; not a Telegram delivery outcome | no query, page or memory content; reservations are not billing |
| `live.turn_started`, `live.turn_finished`, `live.session_disconnected` | Mini App Live boundary | session attempt/model/transport/key identity; turn sequence, duration, byte/character counters, close reason | turn/session success, empty, interrupted, failed or cancelled | no initData, transcript text or audio frames |
| `image.generation_finished`, `image.delivery_finished` | image handlers | provider/model/outcome, generated/delivered counts or reason | separates generation from Telegram delivery | no prompt/base64 |
| `configuration.setting_updated` | configuration owner | setting name and value type | configuration changed | never the value |
| `migration.run_started`, `migration.check_finished`, `migration.apply_started`, `migration.apply_failed`, `migration.apply_finished` | migration runner | mode/version/filename/duration/outcome | deploy schema evidence | no DSN, SQL or params |

Pollinations image HTTP failures include `status_code`. For HTTP 400 or 422 the
adapter records `provider_error_kind` when it recognizes request validation,
an upstream rejection, an unsupported parameter, or a content policy violation.
Provider response messages and bodies stay out of these events.

All exception events carry `error_id` and a scrubbed structured `exception`.
Raw exception messages are suppressed; `message_length` and a bounded
`message_fingerprint` retain correlation while type, stack and cause chain retain
the actionable failure location.
Terminal events that recover from an upstream error use `upstream_error_id` or
the same `error_id`. Every record also carries source/release/environment and the
available request/trace/span/task/execution context from the common envelope.

Synthetic provider example:

```json
{"schema_version":1,"event":"provider.attempt_finished","request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","attempt_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","provider":"gemini","requested_model":"gemini-test","actual_model":"gemini-test","key_suffix":"1234","key_fingerprint":"d55e7c1d4f26d3d8","outcome":"failed","reason_code":"rate_limited","error_id":"cccccccccccccccccccccccccccccccc"}
```

Retention class for all events is restricted operational. Docker rotation is
bounded but not archival. The implemented private Alloy/Loki/Grafana collector
uses 168-hour Loki retention with asynchronous deletion and a two-hour safety
delay; Grafana datasource access grants access to the protected stream. Neither
Docker rotation nor single-host Loki is a host-loss backup. See the
[collector runbook](../ops/observability/README.md) for access and recovery.
