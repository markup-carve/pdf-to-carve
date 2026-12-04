"""Generated source must satisfy the published Carve 0.2 validator."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import carve
import pytest

from pdf_to_carve.model import Document
from pdf_to_carve.pdfium_backend import extract_text_pdf
from pdf_to_carve.pipeline import ConversionOptions, convert, convert_document

ROOT = Path(__file__).parents[1]
PDFS = sorted((ROOT / "examples").glob("*/input.pdf")) + sorted(
    (ROOT / "tests/pdf_corpus").glob("*.pdf")
)


@pytest.fixture
def validator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Exercise --carve-command with the installed 0.2 binding on every OS."""
    path = tmp_path / "carve"

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        source = Path(args[-1]).read_text(encoding="utf-8")
        result = carve.fmt(source) if args[1] == "fmt" else carve.lint(source)
        failed = bool(result["diagnostics"])
        if args[1] == "fmt":
            failed |= result["source"] != source
        return subprocess.CompletedProcess(args, int(failed), "", "")

    monkeypatch.setattr("pdf_to_carve.pipeline.subprocess.run", run)
    return str(path)


TEXTS = (
    "E = mc^2",
    "sum_i = x_i",
    "f_theta(x_i) = y_i",
    "lambda ||theta||^2",
    "[1] footnote",
    "value[2]",
    "a_b_c",
    "x = y = z",
    "a | b",
    "a|b|c",
    "`code`",
    "[1] equals x_1",
    "x_i [1] = 2",
    "pipe | and _",
    "brackets [12] [13]",
    "equal == and x_y",
    "formula a[1] + b[2]",
    "backtick `x` pipe |",
    "[label](url) is literal",
    "[label][ref] is literal",
)


@pytest.mark.parametrize("pdf", PDFS, ids=lambda path: path.stem + "-" + path.parent.name)
@pytest.mark.parametrize("mode", ("text", "auto"))
def test_repository_pdfs_pass_official_validation(pdf: Path, mode: str, validator: str) -> None:
    result = convert(pdf, ConversionOptions(mode=mode, text_threshold=0, carve_command=validator))
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source
    assert carve.to_plain_text(result.source)


@pytest.mark.parametrize("pdf", PDFS, ids=lambda path: path.stem + "-" + path.parent.name)
@pytest.mark.parametrize("mode", ("vision", "hybrid"))
def test_example_pdfs_pass_offline_vision_modes(pdf: Path, mode: str, validator: str) -> None:
    extracted = extract_text_pdf(pdf, 1, None, None)
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=extracted):
        result = convert(pdf, ConversionOptions(mode=mode, carve_command=validator))
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source


@pytest.mark.parametrize("text", TEXTS)
def test_varied_extracted_text_is_canonical_and_preserved(text: str, validator: str) -> None:
    document = Document.from_json(
        {
            "version": 1,
            "blocks": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
        }
    )
    result = convert_document(document, carve_command=validator)
    assert result.diagnostics == ()
    assert carve.fmt(result.source)["source"] == result.source
    assert carve.to_plain_text(result.source).strip() == text


@pytest.mark.parametrize(
    "parts",
    (
        ("= x",),
        ("== equal",),
        ("[label]", "(url)"),
        ("^", "[1]"),
        ("[^1](url)",),
        ("[label](",),
        ("x][y]",),
    ),
)
def test_contextual_escapes_keep_literal_text(parts: tuple[str, ...], validator: str) -> None:
    text = "".join(parts)
    document = Document.from_json(
        {
            "version": 1,
            "blocks": [
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": part} for part in parts],
                }
            ],
        }
    )
    result = convert_document(document, carve_command=validator)
    assert result.diagnostics == ()
    assert carve.to_plain_text(result.source).strip() == text
