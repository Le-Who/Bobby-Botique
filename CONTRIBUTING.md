# Contributing

Read [AGENTS.md](AGENTS.md) for authority, workspace and sensitive-data agreements.
Select implementation/safety contracts through the [standards task index](CODING_STANDARDS.md#task-index).
This guide owns reproducible setup, checks and service isolation; the
[documentation index](docs/README.md) distinguishes current and historical references.

## Reproducible setup

The manifest requires Python `>=3.14,<3.15` and accepts uv `>=0.13.5` so Dependabot can use its bundled version. Install uv `0.13.5` locally to match CI, the production image, and the dependency audit.

```bash
python -m pip install "uv==0.13.5"
uv --version
uv sync --locked
```

Full verification also requires Node.js 24: deployment workflow contract tests
execute the actual JavaScript source guards. Browser-specific setup is below.

`pyproject.toml` is the editable manifest; `uv.lock` fixes exact versions.
Do not update the dependency graph as a side effect of unrelated work.
The bot reads process environment; for local execution with an untracked `.env`:

```bash
uv run --locked --env-file .env python bot.py
```

This starts the real application, can apply migrations and contact Telegram/providers.
It is not an offline verification command. Use dedicated development resources.

## Validation by change type

For a focused Python change, start with the relevant existing test file:

```bash
uv run --locked pytest tests/test_bot_help_catalog.py
```

Replace that example with the affected area. For broader Python/runtime changes,
the CI-aligned local gates are:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy app bot.py
uv run --locked ty check app bot.py --error-on-warning
uv run --locked pytest tests/ --ignore=tests/integration -m "not integration and not browser"
```

CI runs both Mypy and ty against the application and its entry point. Use the
locked development environment for the same library types as CI. To investigate
a ty diagnostic, run `uv run --locked ty check path/to/file.py` and trace the
value to the handler or SDK boundary. Fix the owning contract and add a
regression test when the diagnostic exposes a runtime failure. For live editor
feedback, select the project's virtual environment and its ty executable.
[Editor setup](https://docs.astral.sh/ty/editors/)

`pytest` runs serially by default with a 30-second per-test timeout. Pytest
allocates a separate temporary directory for each run. Focused checks avoid
starting a worker pool and collecting the same tests in every worker.
For a large offline suite, add `-n 2` to use two workers or `-n auto` to match
the CI unit/E2E job. Parallel runs use `--dist=loadgroup`. Browser-only
cases run in the Chromium suite below. Cases marked both `browser` and
`integration` run in the integration suite with Chromium and PostgreSQL.
Unmarked helpers in those modules remain in the unit/E2E suite. Do not use
`-m unit` as a synonym for all non-integration tests: marker coverage differs.

Runtime warnings and unraisable exceptions fail tests. Fix the owning task or
fixture cleanup instead of suppressing async driver errors globally. Offline E2E
cases run without a database; only fixtures that actually acquire a test
connection skip when their explicitly isolated service is missing.

## Source comments

Keep implementation intent in names, types, and tests. Put design rationale or
operational instructions in the relevant guide. The lint step rejects new prose
comments, including TODOs, section banners, and commented-out code. Preserve
required tool directives, interpreter and encoding declarations, and license
notices. Review unfamiliar directives and existing legal headers before editing.

```bash
uv run --locked python scripts/check_comments.py
```

The local check compares the working tree with `HEAD` and the merge base of its
configured upstream, when available. Use `--base REV` for a specific revision.
CI compares the pull request merge tree with the target commit, or a pushed tree with the
preceding commit. A new branch uses the default branch as its base. Each file can
retain only the same comment text and occurrence count it had in the base, so
deleting one comment never permits adding another. Line-number shifts and trailing
whitespace are ignored. A moved file is checked at its new path.

The check covers tracked and non-ignored new first-party sources, including Python,
JavaScript and TypeScript, CSS, HTML/Jinja, PostgreSQL, shell, and the repository's
configuration formats. It also reads inline styles and scripts in HTML and the
shell/JavaScript bodies of supported workflow steps. The Python scanner reads
literal `_SQL` and `_LUA` assignments, literal arguments to recognized database
calls, and literal code passed directly to supported browser and interpreter
runners. It does not trace arbitrary variables or dynamically assembled strings.
Use standalone source files for executable code that needs independent linting.
Markdown, docstrings, other string literals, generated lockfiles, minified files,
vendor/build/cache paths and environment files fall outside the check. Add lexer
coverage when introducing a source format. Use `--inventory` to count existing prose
comments and removable lines, or `--inventory --base REV` to count a Git revision.

## Browser regressions

Browser regressions require Node.js 24 and the exact Playwright
version in `tests/browser/package-lock.json`. Install and run them from the
repository root:

```bash
npm --prefix tests/browser ci --ignore-scripts
node tests/browser/node_modules/playwright/cli.js install --with-deps chromium
GEMAIBOT_REQUIRE_BROWSER_TESTS=1 uv run --locked pytest tests/ -m "browser and not integration" -n 0 --override-ini="addopts=" --timeout=30
```

In PowerShell, set `$env:GEMAIBOT_REQUIRE_BROWSER_TESTS = "1"` before the pytest
command. On Windows the browser installer downloads Chromium; system dependency
installation applies to Linux. Missing Node.js or the package is an optional skip
in a minimal local checkout. The dedicated CI browser job sets the required flag
and uses the official Playwright image, pinned by version and digest, with Chromium
and system dependencies already installed. Its version must match the locked npm
package. The integration job installs the same locked Playwright headless shell
and runs the mixed cases once as part of `-m integration`. To run only those
cases locally, prepare the [disposable database](#database-and-integration-safety)
first, keep the required-browser flag set, and select `-m "browser and integration"`.
Without the database those cases are skipped, not verified.

## Documentation checks

Read [Text editing and UTF-8](CODING_STANDARDS.md#text-editing-and-utf-8) before editing.
Run the encoding scan before and after documentation edits; after edits, also review
source facts and links and check the diff:

```bash
python -X utf8 scripts/check_encoding.py
python -X utf8 scripts/check_docs_links.py
git diff --check
```

The encoding script strictly
decodes tracked and non-ignored new Markdown, rejects unexpected C0/C1 controls
and known mojibake signatures, and never modifies files. Explicit filenames limit
the check to those inputs. It cannot detect every semantically damaged word.
Do not run unrelated runtime/provider tests to validate prose.

CI also runs `python scripts/check_docs_links.py` (current guides; add
`--include-historical` for an archival audit) and `python scripts/check_env_registry.py`.
The latter compares literal readers and explicit Docker forwarding with
`docs/config-registry.json`; after reviewing an intentional source change, refresh
with `python scripts/check_env_registry.py --write`. It does not validate live
environment values, dynamic readers or deployment success. See the
[revision review](docs/revisions-review-2026-09-29.md) for exact coverage.
Supplied `revisions/` bundles are external review inputs, excluded from Ruff and
the current-guide link check; integrated files remain subject to normal gates.

## Database and integration safety

Integration tests appear both in `tests/integration/` and among top-level tests.
They require an explicitly disposable PostgreSQL target with pgvector; some paths
also need isolated Redis. CI uses PostgreSQL 17 and Redis 7 service containers.

```bash
uv run --locked pytest tests/ -m integration -n 0 --override-ini="addopts=" --timeout=30
```

Use an explicitly disposable `TEST_DATABASE_URL`: a single TCP `postgresql://`
or `postgres://` URL with a DNS name, IPv4 or bracketed IPv6, optional port, and
a nonempty database name (UTF-8 percent-encoding is supported). Only the optional
`sslmode` query setting is accepted. The implicit port is `PGPORT`, or 5432.
Socket, multi-host, service-file and query-selected targets are not supported.

If a production URL is configured, give the test database a **different database
name**. Different credentials, host aliases and ports alone do not prove cluster
isolation. An unrecognized configured URL prevents tests from opening a connection.
The only same-name exception requires the *same* literal host (`localhost`,
`127.0.0.1`, or `[::1]`), port and database path spelling in both URLs, with
both `GITHUB_ACTIONS` and `GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL` set to `true`.
Tests may run destructive DDL/DML; transactional fixtures do not protect every
test path. Do not report skipped integration tests as passed.

The real Redis queue-script tests additionally require `TEST_REDIS_URL` pointing
to disposable Redis. They execute the production Lua constants, use UUID-scoped
keys and remove only their own keys. CI uses database 15 of its temporary Redis
service for these cases. The integration command above selects both PostgreSQL
and Redis cases; absent service URLs are reported as skips locally.

CI applies the migration chain twice and checks pending versions before tests.
Before preparing a disposable database manually, read [Database and migrations](CODING_STANDARDS.md#database-and-migrations)
for the migration command's target and write side effects, then set that target
deliberately.

## Tooling and hooks

Pre-commit runs Ruff through `uv run --locked`, using the same version from
`uv.lock` as CI. Install hooks for each clone:

```bash
uv run --locked pre-commit install
uv run --locked pre-commit run documentation-encoding --all-files
```

The local encoding hook checks Markdown filenames supplied by pre-commit; CI runs
the default repository-wide scan. Ruff hooks can auto-fix Python files, so use
the locked `ruff check` and `ruff format --check` commands for read-only review.
Local hook installation is not shared by cloning.

The required `CI` workflow also builds/smokes the production image. It runs
lint, types, unit/E2E, integration, browser and image jobs independently and
retains locked installation with a uv dependency cache. The unit/E2E selector
excludes browser-marked cases, which the dedicated Chromium job runs with its
prerequisites installed.

The separate `CI Advisory` workflow runs on the same pushes and PRs, producing
dependency audit, SBOM and license inventory evidence. Inventories are generated
before the vulnerability audit and uploaded even if that audit fails. Its
observability job validates pinned Compose/Alloy/Loki/HAProxy configuration
and starts the private stack to check readiness and Grafana authentication.
It also verifies end-to-end ingestion of synthetic bot events through the stdout
collector pipeline, including filtering, privacy and query-limit checks.
Advisory failures remain visible, but neither advisory completion nor success
is a deploy prerequisite. All jobs retain strict failure reporting; deploy-time
migration, readiness, authentication and health checks still block a bad release.
Live canary/deployment actions need dedicated credentials and explicit operational
scope; see [dependency maintenance](README.md#dependency-maintenance).

## Review evidence

- Add meaningful regression tests for changed behavior; do not create tests that
  merely duplicate low-impact prose or configuration text.
- Inspect fixtures/targets before execution: a test name does not establish offline
  scope. Start with the smallest meaningful check; broaden for cross-cutting behavior,
  schema, auth, provider or lifecycle changes, and fix regressions caused by the change.
- Run additional checks only when the scope, a failure or an unresolved concern
  warrants them. Report pre-existing failures separately without masking them.
- A review summary should state the change, exact checks/results, and remaining
  gaps. Use [Deployment and readiness](CODING_STANDARDS.md#deployment-and-readiness)
  for the limits of local/service evidence.

For environment changes, apply [Providers, models and configuration](CODING_STANDARDS.md#providers-models-and-configuration);
for async or response changes, apply [Telegram delivery and async work](CODING_STANDARDS.md#telegram-delivery-and-async-work).
Test data and sensitive findings follow [Credentials, authentication and webhooks](CODING_STANDARDS.md#credentials-authentication-and-webhooks);
message-bearing logs follow [Logging and private observability](CODING_STANDARDS.md#logging-and-private-observability).
