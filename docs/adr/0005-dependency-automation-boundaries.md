# ADR 0005 — Separate dependency scheduling, upgrade risk and toolchains

**Status** Accepted

## Separate exact scheduling and upgrade risk

The frontier audit and Python Dependabot jobs run every Monday UTC. Maintain the
Docker base on its existing fourteen-day cadence through Dependabot's Fugit
weekday modulo. Dependabot proposes dependency pull requests. The audit records
how the current lock and manifest compare with package index releases after a
seven-day cooldown, and tests candidate resolution for Linux and Windows.
Manual dispatch provides a fresh audit between scheduled runs.

Dependabot also checks workflow actions every Monday at 08:00 UTC with a
seven-day release cooldown. Each action update gets its own PR so reviewers
can check runner requirements, input and output changes, and permissions.
[GitHub Actions update policy](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/secure-your-dependencies/auto-update-actions)

The Python image tag in `Dockerfile` identifies the supported minor line.
Dependabot can refresh its digest and propose patch updates within that line.
For a Python major or minor upgrade, change the project Python requirement,
image tag, and CI targets in one reviewed change. The Docker update rule follows
the new tag automatically. The image build creates the virtual environment with
the base image's interpreter. [Docker tag rules](https://github.com/dependabot/dependabot-core/tree/main/docker#supported-tag-schemas)

A complete audit of the current default branch maintains one open issue while
resolvable candidates need review. A complete audit with no actionable findings
closes the issue. A later actionable audit opens a new issue. Reviewers can use
the report to decide whether to update the lock or change a manifest constraint.

Group eligible Python minor and patch releases. Review provider SDKs and
pre-1.0 packages in individual pull requests. A minor release can change a
pre-1.0 interface, and provider releases can change API defaults, request
serialization, or retry behavior even when the dependency still resolves.

Dependabot skips Tenacity 9.2.1 because the locked Google Gen AI SDK requires
`tenacity<9.2.0`. The frontier audit checks the newest eligible Tenacity release
independently of this exception. Review the exception with each Google SDK
update. Remove it when the locked SDK permits 9.2.1 or the frontier resolves
that release. [Dependabot job](https://github.com/Le-Who/Bobby-Botique/actions/runs/46841338839)

Use canonical package names in `pyproject.toml`. Dependabot's uv updater has
failed to rewrite a manifest requirement when its case differs from the
canonical name in `uv.lock`. The repository validates the spelling in
both direct dependency scopes.

Sources [Dependabot configuration](../../.github/dependabot.yml),
[frontier workflow](../../.github/workflows/dependency-frontier.yml) and
[Dependabot's fortnightly scheduling discussion](https://github.com/dependabot/dependabot-core/issues/12246).
See also [the uv updater's name-matching issue](https://github.com/dependabot/dependabot-core/issues/14119).

## Toolchain boundaries

The bot image installs the exact production graph from `uv.lock`. Local
reproduction, CI, and the bot image use uv 0.13.5. The manifest accepts uv 0.13.5
or later so Dependabot can resolve with its bundled uv. Redis maintenance runs on
the Ubuntu host, so its Ruff target is Python 3.12 while the bot targets Python
3.14. Ruff formatting is scoped to code. External review bundles and Markdown
keep their own review and encoding checks.

The Google Gen AI SDK range starts at the tested 3.6.1 release and stops before
4.0. The Gemini Developer API client explicitly selects `v1beta` for preview
models and API features because version 3 of the SDK defaults to `v1`. The
provider tests use the SDK's default HTTPX2 transport and check both speech
request serialization and the number of paid request attempts. [Google Gen AI SDK 3.0.0 release](https://github.com/googleapis/python-genai/releases/tag/v3.0.0), [TTS runtime controls](../runtime-controls.md)

The OpenAI SDK range starts at 3.59.0, tested with the actual SDK's Responses API
request and streaming paths. The upper bound of 4.0 reserves the next major
upgrade for review. The lockfile records the exact version installed in
production. [OpenAI SDK 3.59.0 release](https://github.com/openai/openai-python/releases/tag/v3.59.0)

Ruff leaves guarded imports in place. Some configuration failures occur before
logging is configured, so the startup error path uses standard output.
Interactive diagnostics and benchmarks also need standard output. The project
allows explicit `try/except` cleanup and places files that need a longer-lived
handle under their owning code's lifetime.

Sources [project configuration](../../pyproject.toml),
[production image](../../Dockerfile) and [verification guide](../../CONTRIBUTING.md).
