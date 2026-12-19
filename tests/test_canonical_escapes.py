"""Strict validation returns the minimal escapes the official formatter writes."""

import io
import json
import re
import subprocess
import sys
from pathlib import Path

import carve
import pytest

from pdf_to_carve.model import Document
from pdf_to_carve.pipeline import ConversionOptions, convert, convert_document

ROOT = Path(__file__).parents[1]
COMPARISON = ROOT / "docs/comparisons/php-pdfparser-v3.3.0"
_POS = r'"pos": \{[^}]*\}, '


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Model the carve CLI with the pinned binding: `fmt` prints, `--check` compares."""

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        source = Path(args[-1]).read_bytes().decode("utf-8")
        if args[1] == "ast":
            assert "--no-positions" in args
            tree = json.dumps(carve.parse(source)["tree"])
            return subprocess.CompletedProcess(args, 0, re.sub(_POS, "", tree).encode(), b"")
        if args[1] == "lint":
            failed = bool(carve.lint(source)["diagnostics"])
            return subprocess.CompletedProcess(args, int(failed), "", "")
        result = carve.fmt(source)
        if "--check" in args:
            failed = bool(result["diagnostics"]) or result["source"] != source
            return subprocess.CompletedProcess(args, int(failed), "", "")
        return subprocess.CompletedProcess(args, 0, result["source"].encode("utf-8"), b"")

    monkeypatch.setattr("pdf_to_carve.pipeline.subprocess.run", run)
    return str(tmp_path / "carve")


def _paragraph(text: str) -> Document:
    block = {"type": "paragraph", "content": [{"type": "text", "text": text}]}
    return Document.from_json({"version": 1, "blocks": [block]})


def test_a_literal_emphasis_pair_passes_strict_validation(cli: str) -> None:
    result = convert_document(_paragraph("*not emphasis*"), carve_command=cli)
    assert result.diagnostics == ()
    assert result.source == "\\*not emphasis*\n"


@pytest.mark.parametrize(
    "text",
    (
        "*not emphasis*, _not emphasis_, [not a link], 2 | 3, C:\\docs\\file, and a `backtick.",
        "/not italic/ and ~not strike~ and {=not mark=}",
        "see [x](y) then [n] and <https://example.com>",
        "**bold?** #tag @user :smile: %%comment",
    ),
)
def test_literal_markup_characters_keep_their_text(cli: str, text: str) -> None:
    result = convert_document(_paragraph(text), carve_command=cli)
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source
    plain = carve.to_plain_text(convert_document(_paragraph(text)).source)
    assert carve.to_plain_text(result.source) == plain


@pytest.mark.parametrize("mode", ("text", "auto"))
def test_the_comparison_pdf_passes_strict_validation(cli: str, mode: str) -> None:
    options = ConversionOptions(mode=mode, text_threshold=0, carve_command=cli)
    result = convert(COMPARISON / "input.pdf", options)
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source


def test_the_hybrid_capture_passes_strict_validation(cli: str) -> None:
    from pdf_to_carve.pipeline import convert_json

    result = convert_json(COMPARISON / "ours-hybrid/extraction.json", cli)
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source


def test_an_empty_document_passes_strict_validation(cli: str) -> None:
    result = convert_document(Document.from_json({"version": 1, "blocks": []}), carve_command=cli)
    assert result.diagnostics == ()
    assert result.source == carve.fmt("")["source"]


def test_a_carriage_return_in_code_survives_formatting(cli: str) -> None:
    block = {"type": "code_block", "text": "hello\rworld"}
    document = Document.from_json({"version": 1, "blocks": [block]})
    result = convert_document(document, carve_command=cli)
    assert result.diagnostics == ()
    assert "hello\rworld" in result.source


def test_the_output_file_holds_the_canonical_bytes(cli: str, tmp_path: Path) -> None:
    from pdf_to_carve.cli import main

    source = tmp_path / "doc.json"
    output = tmp_path / "doc.crv"
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}
        for text in ("*not emphasis*", "second")
    ]
    source.write_text(json.dumps({"version": 1, "blocks": paragraphs}), encoding="utf-8")
    assert main([str(source), "--from-json", "--carve-command", cli, "-o", str(output)]) == 0
    assert output.read_bytes() == b"\\*not emphasis*\n\nsecond\n"


def test_stdout_holds_the_canonical_bytes(
    cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_to_carve.cli import main

    source = tmp_path / "doc.json"
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}
        for text in ("*not emphasis*", "second")
    ]
    source.write_text(json.dumps({"version": 1, "blocks": paragraphs}), encoding="utf-8")
    raw = io.BytesIO()
    # A stream that translates like Windows stdout.
    stdout = io.TextIOWrapper(raw, encoding="utf-8", newline="\r\n")
    monkeypatch.setattr("sys.stdout", stdout)
    assert main([str(source), "--from-json", "--carve-command", cli]) == 0
    stdout.flush()
    assert raw.getvalue() == b"\\*not emphasis*\n\nsecond\n"


def test_writer_output_that_fails_lint_is_not_repaired(
    cli: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fmt would turn this unclosed fence into an empty admonition and drop "important".
    defective = " ::: note important\n"
    monkeypatch.setattr("pdf_to_carve.pipeline.to_carve", lambda *_args, **_kwargs: defective)
    result = convert_document(_paragraph("x"), carve_command=cli)
    assert result.diagnostics
    assert result.source == defective


def test_stdout_is_utf8_whatever_the_locale(
    cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_to_carve.cli import main

    source = tmp_path / "doc.json"
    block = {"type": "paragraph", "content": [{"type": "text", "text": "*café*"}]}
    source.write_text(json.dumps({"version": 1, "blocks": [block]}), encoding="utf-8")
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n"))
    stdout = sys.stdout
    assert main([str(source), "--from-json", "--carve-command", cli]) == 0
    assert raw.getvalue() == "\\*café*\n".encode()
    assert (stdout.encoding, sys.stdout) == ("cp1252", stdout)


def test_a_format_with_another_tree_is_not_returned(
    cli: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(carve, "fmt", lambda _source: {"source": "changed\n", "diagnostics": []})
    result = convert_document(_paragraph("kept"), carve_command=cli)
    assert result.source == "kept\n"
    assert result.diagnostics
