import re
import tomllib
from pathlib import Path

from packaging.specifiers import SpecifierSet

WORKFLOW_PATH = Path(".github/workflows/deploy.yml")
DOCKERFILE_PATH = Path("Dockerfile")
DOCKERIGNORE_PATH = Path(".dockerignore")


def _workflow() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def test_deploy_forwards_telegraph_privacy_opt_in() -> None:
    workflow = _workflow()

    assert "TELEGRAPH_PUBLICATION_ENABLED: ${{ secrets.TELEGRAPH_PUBLICATION_ENABLED || 'false' }}" in workflow
    assert "envs:" in workflow
    assert "TELEGRAPH_PUBLICATION_ENABLED" in workflow.split("envs:", 1)[1].splitlines()[0]
    assert '-e TELEGRAPH_PUBLICATION_ENABLED="$TELEGRAPH_PUBLICATION_ENABLED"' in workflow


def test_deploy_waits_for_successful_ci_on_active_branch() -> None:
    workflow = _workflow()

    assert "workflow_run:" in workflow
    assert 'workflows: ["CI"]' in workflow
    assert "branches: [vps_testai]" in workflow
    assert "github.event.workflow_run.conclusion == 'success'" in workflow


def test_deploy_uses_exact_verified_commit_and_serializes_runs() -> None:
    workflow = _workflow()

    assert "concurrency:" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "ref: ${{ github.event.workflow_run.head_sha }}" in workflow
    assert "${{ github.event.workflow_run.head_sha }}" in workflow
    assert "IMAGE_TAG" in workflow
    assert "docker pull $REGISTRY/$REPO:$IMAGE_TAG" in workflow
    assert "docker pull $REGISTRY/$REPO:latest" not in workflow


def test_deploy_classifies_dependency_scope_before_exposing_production_secrets() -> None:
    workflow = _workflow()
    scope_job = workflow.split("  classify-dependency-scope:", 1)[1].split("  build-and-deploy:", 1)[0]
    deploy_job = workflow.split("  build-and-deploy:", 1)[1]

    assert "pull-requests: read" in scope_job
    assert "secrets." not in scope_job
    assert "listPullRequestsAssociatedWithCommit" in scope_job
    assert "github.rest.pulls.listFiles" in scope_job
    assert "scripts/dependency_deploy_scope.py" in scope_job
    assert "needs: classify-dependency-scope" in deploy_job
    assert "DEPENDENCY_ROLLBACK_ALLOWED" in deploy_job
    assert "DEPENDENCY_BASE_SHA" in deploy_job


def test_deploy_preserves_previous_container_until_candidate_is_healthy() -> None:
    workflow = _workflow()

    assert "tg-bot-previous" in workflow
    assert "docker rename tg-bot tg-bot-previous" in workflow
    assert 'PREVIOUS_SHA="${PREVIOUS_IMAGE##*:}"' in workflow
    assert '"$PREVIOUS_SHA" = "$DEPENDENCY_BASE_SHA"' in workflow
    assert "Automatic rollback is armed" in workflow
    assert "Automatic rollback is not armed" in workflow
    assert "Restoring previous bot container" in workflow
    assert "Previous bot container restored and healthy" in workflow
    assert "docker rm tg-bot-previous" in workflow


def test_deploy_retries_build_without_hiding_second_failure() -> None:
    workflow = _workflow()
    initial_build = workflow.split("- name: Build and push Docker image", 1)[1].split(
        "- name: Retry build on transient failure", 1
    )[0]
    retry_build = workflow.split("- name: Retry build on transient failure", 1)[1].split(
        "- name: Prepare secrets for SSH", 1
    )[0]

    assert "continue-on-error: true" in initial_build
    assert "if: steps.build_image.outcome == 'failure'" in retry_build
    assert "continue-on-error: true" not in retry_build


def test_deploy_fails_closed_when_runtime_health_checks_expire() -> None:
    workflow = _workflow()

    assert "tg_api_is_ready()" in workflow
    assert "http://tg-api:8081/bot{token}/getMe" in workflow
    assert "docker exec tg-api wget" not in workflow
    assert "Existing Local Bot API container is unhealthy; recreating" in workflow
    assert "Telegram Bot API health check failed" in workflow
    assert 'curl -fsS "http://localhost:${PORT:-10000}/ready"' in workflow
    assert "docker logs --tail" not in workflow
    assert (
        "status={{.State.Status}} restarting={{.State.Restarting}} "
        "exit={{.State.ExitCode}} restart_count={{.RestartCount}} image={{.Config.Image}}"
    ) in workflow
    assert "Bot health check failed" in workflow


def test_production_image_installs_only_the_committed_uv_lock() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    dockerignore = DOCKERIGNORE_PATH.read_text(encoding="utf-8")
    manifest = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    python_image = re.fullmatch(
        r"FROM python:(\d+\.\d+(?:\.\d+)?)-slim@sha256:[0-9a-f]{64}", dockerfile.splitlines()[0]
    )

    assert 'python -m pip install --no-cache-dir "uv==0.13.5"' in dockerfile
    assert python_image is not None, "The production Python image must use a versioned tag and a digest."
    assert python_image[1] in SpecifierSet(manifest["project"]["requires-python"])
    assert "COPY pyproject.toml uv.lock ./" in dockerfile
    assert "--mount=type=cache,target=/root/.cache/uv" in dockerfile
    assert "uv sync --locked --no-dev --no-install-project" in dockerfile
    assert "COPY scripts/dependency_pillow.py ./scripts/" in dockerfile
    assert "&& .venv/bin/python scripts/dependency_pillow.py --prune" in dockerfile
    assert "--python /usr/local/bin/python --no-python-downloads" in dockerfile
    assert 'ENV PATH="/app/.venv/bin:$PATH"' in dockerfile
    assert "requirements.txt" not in dockerfile
    assert "uv.lock" not in dockerignore
