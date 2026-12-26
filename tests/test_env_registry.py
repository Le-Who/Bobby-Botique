"""Static config checks must inspect actual syntax, never a live environment."""

import json

import pytest

from scripts.check_env_registry import inventory, main


def test_inventory_ignores_comments_and_distinguishes_docker_forwarding(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/config.py").write_text(
        'import os\n# os.getenv("FAKE")\nx = os.getenv("ACTUAL", "safe")\ny = _load_single_model("MODEL", "chosen")\n',
        encoding="utf-8",
    )
    workflow = tmp_path / ".github/workflows/deploy.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        'env:\n  WORKFLOW_ONLY: ${{ secrets.WORKFLOW_ONLY }}\nrun: docker run -e ACTUAL="$ACTUAL" image\n',
        encoding="utf-8",
    )
    rows = inventory(tmp_path)
    assert set(rows) == {"ACTUAL", "MODEL"}
    assert rows["ACTUAL"]["deploy"] is True
    assert rows["MODEL"]["deploy"] is False


def test_registry_detects_new_readers_and_does_not_consult_environment(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    source = tmp_path / "app/config.py"
    source.write_text('import os\nx = os.getenv("KEY")\n', encoding="utf-8")
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps(inventory(tmp_path)), encoding="utf-8")
    monkeypatch.setenv("KEY", "private-value-must-not-be-read")
    assert main(["--repo", str(tmp_path), "--registry", "registry.json"]) == 0
    source.write_text('import os\nx = os.getenv("NEW_KEY")\n', encoding="utf-8")
    assert main(["--repo", str(tmp_path), "--registry", "registry.json"]) == 1


def test_inventory_finds_each_reader_in_isolation(tmp_path):
    app = tmp_path / "app"
    (app / "observability").mkdir(parents=True)
    for index, reader in enumerate(
        (
            'os . ｇｅｔｅｎｖ("NORMALIZED")',
            'os.environ.get("MAPPING")',
            'os.environ["INDEX"]',
            '_load_and_clean_keys("KEYS")',
            '_load_int_env("NUMBER")',
            '_load_single_model("MODEL")',
            '_load_gemini_role_model("ROLE")',
            '_load_available_models("MODELS")',
        )
    ):
        (app / f"reader{index}.py").write_text(reader, encoding="utf-8")
    mapping = 'source.get("LEVEL")\n_positive_int(source, "LIMIT", 1)'
    (app / "observability/config.py").write_text(mapping, encoding="utf-8")
    (app / "other.py").write_text(mapping, encoding="utf-8")

    rows = inventory(tmp_path)
    assert set(rows) == {
        "NORMALIZED",
        "MAPPING",
        "INDEX",
        "KEYS",
        "NUMBER",
        "MODEL",
        "ROLE",
        "MODELS",
        "LEVEL",
        "LIMIT",
    }
    for name in ("LEVEL", "LIMIT"):
        assert rows[name]["readers"] == ["app/observability/config.py"]


def test_inventory_rejects_invalid_python_even_without_readers(tmp_path):
    (tmp_path / "bot.py").write_text("def broken(", encoding="utf-8")
    with pytest.raises(SyntaxError):
        inventory(tmp_path)
