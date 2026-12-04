# Pollinations and Daily Croc operations

Control behavior below is covered by local tests and browser checks with fixtures.
Paid/live provider generation is not performed by those checks.

## Authentication and models

Pollinations generation uses the server-side key from the existing provider-key store or `POLLINATIONS_API_KEY`. A 401/403 requires checking the key/permissions; a 402 requires checking the Pollen balance and key budget. There is no anonymous Flux fallback. Image failures remain best-effort for daily delivery. Crocodile text generation does not use Pollinations.

The public [image catalog](https://gen.pollinations.ai/image/models) supplies current image model IDs, aliases, and publisher metadata. Saved aliases remain usable. The admin UI retains unavailable saved selections instead of silently selecting another model. No keys are sent to the browser.

Both the default image selector and each puzzle's image selector group available models by API source: **Pollinations** and **FTA**. This grouping is independent of the model publisher (for example, OpenAI or Qwen). Text-model selectors remain Gemini-only.

## Admin Daily Croc

In `/admin_daily#croc`, the shared Gemini default applies to daily and ordinary Crocodile. Each process can override it independently:

| Process | Setting key |
| --- | --- |
| Word generation, including fast words | `daily_croc_text_model_words` |
| Category classification | `daily_croc_text_model_category` |
| Hints, including background prewarming | `daily_croc_text_model_hints` |
| Semantic answer checking | `daily_croc_text_model_judge` |
| Daily image-prompt descriptions | `daily_croc_text_model_image_prompt` |

An empty override (**Наследовать общую**) uses the historical `daily_croc_text_model` default; if that is also empty, the existing automatic scheme remains. Existing selections need no migration. Calls for explicit selections use `google-genai` and existing Gemini key management, not Pollinations.

**Авто** preserves the previous generation scheme. Existing words, image prompts, and prepared session hints are not regenerated automatically. New AI results are cached separately by selected model. Exact-match checks remain local; other answers are judged by the selected Gemini model, which returns both score and hint in one request. An unavailable judge does not consume a player's attempt. Local word banks and deterministic fallback hints remain available.

Model/prompt forms submit the settings revision actually loaded by that editor.
A conflicting save returns 409 and preserves the selected values for explicit
comparison/reload. Existing reserve model chains are retained when changing a
primary selection. Prompt-only saves do not require a newly available model.

**Модель изображения по умолчанию** selects an actual Pollinations catalog model for newly created puzzles, not just a provider. The `daily_croc_image_model` setting stores its canonical ID; legacy `pollinations` maps to `qwen-image`, and FTA remains available. Catalog aliases are resolved when saving. A catalog outage leaves the saved setting unchanged. Each existing puzzle keeps its own model; its card selector still controls actual regeneration. Changing a word does not reset that image-model choice.

Ordinary Crocodile currently has no image-generation step. Per-puzzle image overrides remain specific to that daily puzzle; this shared text-model setting does not introduce a new image feature into ordinary games.

### Automatic image quota

**Лимит автоматических изображений в час** stores `daily_croc_image_quota_per_hour` in existing global settings (no migration). The default is 6 attempts per UTC calendar hour, enough for Easy/Hard over today and the two-day image horizon. Allowed values are 0–1000; 0 pauses automatic images. Saving changes the limit without resetting consumed attempts; other workers pick it up within the settings cache's 30-second TTL. Invalid stored values fall back to 6.

The budget covers Pollinations and FTA automatic generation. One puzzle attempt consumes one slot, including failures and an FTA → Pollinations fallback, so outages cannot trigger unlimited automatic retries. Redis shares the counter across workers; without Redis the fallback is process-local, not a global cap. The bucket rolls over each hour. Text-capable delivery remains available without an image.

Admin card regeneration (web and Telegram) and **Подготовить день** bypass this automatic quota. They still use the [shared Pollinations attempt limit](runtime-controls.md#генерация-изображений-через-pollinations) when they send a request to Pollinations. Provider limits and preparation locks still apply. Player completion can set `force_image`, so quota bypass requires an explicit admin operation. Authenticated `GET/POST /api/admin/dailycroc/image-quota` reads/saves the limit (`{"limit":6}` for POST).

## Prepare an arbitrary day

Daily 2048 builds its challenge locally and does not call an AI provider or consume
model quota. Automatic preparation retries a date once after one second for a
database timeout or connection failure. It reads an existing challenge before any
revision-zero insertion, so a lost commit acknowledgment recovers the saved puzzle.
After exhausted transient failures, future dates are deferred without suppressing
today's ready challenge. Today's failure and nontransient errors still propagate;
peer tasks are cancelled and awaited when preparation exits exceptionally.

Daily Tarot retries an individual interpretation for timeout, network and 503
failures up to three generation rounds, with 15- and 30-second delays or a longer
provider retry delay. Existing per-request timeouts and key-attempt caps remain;
the administrative job owns its overall 30-minute execution budget. Routing opts
into retaining the actual failure category, so a temporary cooldown is distinct
from real quota or credential failure. Initial key unavailability does not start
a retry loop. Already saved interpretations are skipped during ordinary preparation;
generation retries do not replay persistence, progress updates or delivery. Content
revision and ownership checks still fence writes, and cancellation propagates.

### Recovery from temporary text-provider failures

Crocodile text calls permit at most two key attempts for timeout, network or
overload errors. Each dispatch reserves its own model quota; the replacement
excludes the failed key. The existing overall timeout remains bounded (normally
30 seconds), with roughly two thirds available to the first attempt. Explicit
model chains share the remaining deadline across candidates. Provider retry
delays are respected within that deadline. The semantic judge retains its own
retry loop and uses one key attempt per call. Caller cancellation propagates
without penalizing a key or starting another request.

The local word bank only supplies unused words of the requested difficulty.
When AI returns a valid word that was already used (including an е/ё spelling
variant), word selection requests a different candidate with explicit rejection
feedback. This allows at most three candidate generations, each through the same
configured model chain and quota admission, for at most 90 seconds of provider-call
budgets at the default timeout. Malformed content or an exhausted provider call
ends candidate recovery immediately; duplicate content does not penalize a key.
If that bank is exhausted and AI generation fails, preparation remains incomplete
for the next hourly scheduler pass; it never reuses an old word or lowers difficulty.

Trivia retries each question lane up to three times for recognized transient
generation failures, waiting 15 and 30 seconds. A completed main lane is retained
while the super lane retries. Publication is outside this retry loop. Exhausted
transient failures set a 15-minute future-date cooldown, allowing the next hourly
pass to recover; other failures retain the three-hour cooldown. Cancellation,
quota exhaustion and invalid output are not retried by this wrapper. These bounds
avoid an unbounded request storm during a provider outage.

Trivia still runs the global bank audit and all applicable pairwise duplicate
checks before publication. With inherited model routing, the pairwise judge
reuses the model that most recently returned a validated verdict for later pairs
in the same validation run. This avoids repeatedly waiting on a failing primary
after its fallback succeeds. Invalid responses and cancelled requests do not
change that preference. Each new run starts with its configured model, and an
explicit `daily.trivia.deduplicate` model plan retains its configured order.
This does not change stored model settings, quota accounting or duplicate checks.

### Administrative preparation

Choose a date in **Подготовка дня**, including a date absent from the calendar:

- **Проверить готовность** reads persisted Easy/Hard assets only; it never creates puzzles or calls a model.
- **Подготовить день** queues both difficulties and fills missing assets without forcing regeneration, changing existing words, or clearing player progress. The page polls until the job finishes and refreshes the calendar.
- Readiness displays word, hints, image prompt, and image separately. Delivery can be ready without art, but **Всё готово** requires all four parts for both difficulties. Missing art due to quota/provider failure is reported as partial, not success.

The read endpoint remains `GET /api/admin/dailycroc/day?date=YYYY-MM-DD`.
Administrative generation uses authenticated, CSRF-protected Daily job preflight
and admission. The legacy `POST /api/admin/dailycroc/day/prepare` is a short adapter
requiring `date` and `operation_id`. Image replacement and word reset additionally
require the puzzle's `expected_revision`. New jobs run in the shared `daily` lane;
there is no separate fire-and-forget preparation task. The queue has a 30-minute
admission-age limit and Crocodile has a separate ten-minute execution budget.
Terminal status is retained for one day. Confirmed partial generation records
actual generated/skipped/failed/remaining counts; uncertain delivery is not
automatically retried. Status lookup recovers a lost admission response using the
same operation ID. See [Daily jobs](runtime-controls.md#daily-jobs-и-ревизии-редакторов).

Generation writes carry a content revision and ownership token. A newer edit or
generation invalidates an older result before publication. After play starts,
the target word, hints and existing image identity are frozen; the first image
may still fill an empty slot. Persisted word plus three distinct hints is enough
to start play while optional prompt/art work continues. Provider calls do not
hold database row locks. Explicit admin preparation bypasses the automatic image
quota, while provider limits, content revision and ownership checks still apply.

## Natal smoke and dependency validation

The dependency narrative below is a dated implementation record, not a new
validation result. Use `pyproject.toml`, `uv.lock` and the current CI/deploy
workflows for authoritative dependency state.

Both natal CLI entrypoints default to the configured `ADMIN_ID`. That user must already exist in `users`; `--user-id` can select another existing test user. Smoke checks this before generating a report and never creates a synthetic user. City performance thresholds remain unchanged.

The 2026-09-07 Dependency Frontier Audit was produced from a newer baseline than the initial local checkout. Before pushing, the upstream migration to google-genai 2.19.0 and structlog 26.1.0 was integrated and preserved. Compatible patch updates were layered on top: cryptography 50.0.1, pydantic 2.13.5 / pydantic-core 2.46.5, and pypdf 6.16.2. Further upgrades outside the current manifest policy remain deferred. Deployment and paid live generation require a separate operational run.
