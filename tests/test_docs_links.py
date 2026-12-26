import subprocess

from scripts.check_docs_links import check_document, headings, main


def test_inline_code_duplicate_headings_and_encoded_paths(tmp_path):
    target = tmp_path / "my guide.md"
    target.write_text("# Use `config`\n# Use config\n# Use config-1\n", encoding="utf-8")
    assert headings(target) >= {"use-config", "use-config-1", "use-config-1-1"}
    doc = tmp_path / "README.md"
    doc.write_text("[ok](my%20guide.md#use-config)\n[again](<my guide.md#use-config-1>)\n", encoding="utf-8")
    assert check_document(doc, tmp_path) == []


def test_negative_links_reference_links_and_fenced_examples(tmp_path):
    doc = tmp_path / "README.md"
    doc.write_text(
        "# Title\n[bad](#missing)\n[ref][guide]\n\n[guide]: absent.md\n````md\n```\n[example](not-real.md)\n````\n",
        encoding="utf-8",
    )
    errors = check_document(doc, tmp_path)
    assert len(errors) == 2
    assert any("missing" in error for error in errors)
    assert any("absent.md" in error for error in errors)


def test_explicit_anchor_and_repository_root_link(tmp_path):
    doc = tmp_path / "README.md"
    doc.write_text('<a id="custom"></a>\n[ok](#custom)\n[also](/README.md#custom)\n', encoding="utf-8")
    assert check_document(doc, tmp_path) == []


def test_shared_anchor_diagnostics_refresh_between_runs(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    guide = tmp_path / "guide.md"
    guide.write_text("# Start\n", encoding="utf-8")
    (tmp_path / "a.md").write_text("[start](guide.md#start)\n[missing](guide.md#end)\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("[again](/guide.md#start)\n", encoding="utf-8")
    args = ["--root", str(tmp_path)]

    assert main(args) == 1
    assert capsys.readouterr().out.splitlines() == [
        "a.md:2: missing anchor: guide.md#end",
        "FAIL: 3 Markdown documents; 1 link errors",
    ]
    guide.write_text("# End\n", encoding="utf-8")
    assert main(args) == 1
    assert capsys.readouterr().out.splitlines() == [
        "a.md:1: missing anchor: guide.md#start",
        "b.md:1: missing anchor: /guide.md#start",
        "FAIL: 3 Markdown documents; 2 link errors",
    ]
    guide.write_text("# Start\n# End\n", encoding="utf-8")
    assert main(args) == 0
