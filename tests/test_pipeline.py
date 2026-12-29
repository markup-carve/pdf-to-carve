import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymupdf
import pytest
from jsonschema import validate

from pdf_to_carve.model import DocumentError, document_to_json
from pdf_to_carve.pipeline import (
    ConversionOptions,
    _baseline_prompt,
    _official_check,
    convert,
    convert_document,
)

EMPTY = {"version": 1, "blocks": []}
REPORT_SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures" / "migration-report-schema.json").read_text()
)


def test_conversion_result_exposes_versioned_fidelity_report() -> None:
    from pdf_to_carve.model import Document
    from pdf_to_carve.pipeline import ConversionResult

    result = ConversionResult(
        "text",
        Document.from_json(EMPTY),
        "hybrid",
        ("parser rejected output",),
        ("page 1 reading order inferred",),
        "pdf",
    )
    assert result.report.schema_version == 2
    assert result.report.source_format == "pdf"
    assert [(item.code, item.fidelity, item.confidence) for item in result.report.diagnostics] == [
        ("fidelity-unverified", "dropped", "fallback"),
        ("validation-failed", "dropped", "fallback"),
    ]
    assert result.report.as_dict()["schemaVersion"] == 2
    validate(result.report.as_dict(), REPORT_SCHEMA)


def test_shared_extraction_fixture_replays_output_and_diagnostics() -> None:
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "importer-fidelity.json").read_text()
    )
    from pdf_to_carve.model import Document

    result = convert_document(Document.from_json(json.loads(fixture["input"])))
    validate(result.report.as_dict(), REPORT_SCHEMA)
    assert fixture["runner"] == "external"
    assert fixture["repository"] == "markup-carve/pdf-to-carve"
    assert result.report.schema_version == 2
    assert result.report.source_format == fixture["sourceFormat"]
    assert result.source == fixture["expected"]["output"]
    actual = [
        {"code": item.code, "fidelity": item.fidelity, "confidence": item.confidence}
        for item in result.report.diagnostics
    ]
    assert actual == fixture["expected"]["diagnostics"]


def test_physical_image_import_fails_closed_without_warnings() -> None:
    from pdf_to_carve.model import Document
    from pdf_to_carve.pipeline import ConversionResult

    result = ConversionResult("", Document.from_json(EMPTY), "vision", source_format="image")
    assert [(item.code, item.fidelity, item.confidence) for item in result.report.diagnostics] == [
        ("fidelity-unverified", "dropped", "fallback")
    ]
    validate(result.report.as_dict(), REPORT_SCHEMA)


def _pdf(path: Path, pages: int = 1) -> None:
    doc = pymupdf.open()
    for number in range(pages):
        page = doc.new_page()
        page.insert_text((20, 30), f"Page {number + 1} searchable evidence")
    doc.save(path)
    doc.close()


def test_hybrid_supplies_positioned_text_and_reuses_cache(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    options = ConversionOptions(mode="hybrid", api_key="x", cache_dir=tmp_path / "cache")
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=EMPTY) as transcribe:
        first = convert(pdf, options)
        second = convert(pdf, options)
    assert first.mode == second.mode == "hybrid"
    assert transcribe.call_count == 1
    assert "searchable evidence" in transcribe.call_args.kwargs["context"]
    assert "TRUSTED TEXT-MODE BASELINE JSON" in transcribe.call_args.kwargs["context"]


def test_cache_separates_endpoints(tmp_path: Path) -> None:
    image = tmp_path / "page.png"
    image.write_bytes(b"image")
    asked = []

    def transcribe(*_args: Any, base_url: str, **_kwargs: Any) -> dict[str, Any]:
        asked.append(base_url)
        return EMPTY

    with patch("pdf_to_carve.pipeline.transcribe_images", side_effect=transcribe):
        for url in ("https://a.invalid/v1", "https://b.invalid/v1", "https://a.invalid/v1/"):
            options = ConversionOptions(
                mode="vision", api_key="x", base_url=url, cache_dir=tmp_path / "cache"
            )
            convert(image, options)
    assert asked == ["https://a.invalid/v1", "https://b.invalid/v1"]


@pytest.mark.parametrize(
    "answer", [{"version": 2, "unknown": True, "blocks": []}, {"version": 1, "blocks": [None]}]
)
def test_hybrid_rejects_an_invalid_answer_and_does_not_cache_it(
    tmp_path: Path, answer: dict[str, object]
) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    cache = tmp_path / "cache"
    options = ConversionOptions(mode="hybrid", api_key="x", cache_dir=cache)
    with (
        patch("pdf_to_carve.pipeline.transcribe_images", return_value=answer),
        pytest.raises(DocumentError),
    ):
        convert(pdf, options)
    assert not list(cache.glob("*.json"))


def test_invalid_cache_entry_is_asked_for_again(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    cache = tmp_path / "cache"
    options = ConversionOptions(mode="hybrid", api_key="x", cache_dir=cache)
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=EMPTY) as transcribe:
        convert(pdf, options)
        (entry,) = cache.glob("*.json")
        entry.write_text('{"version": 2, "blocks": []}', encoding="utf-8")
        convert(pdf, options)
        convert(pdf, options)
    assert transcribe.call_count == 2


def test_hybrid_keeps_deterministic_wording_when_visual_output_changes_it(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    changed = {
        "version": 1,
        "blocks": [{"type": "paragraph", "content": [{"type": "text", "text": "Invented"}]}],
    }
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=changed):
        result = convert(pdf, ConversionOptions(mode="hybrid", api_key="x"))
    assert "searchable evidence" in result.source
    assert "Invented" not in result.source


def test_hybrid_baseline_prompt_is_bounded_valid_json() -> None:
    document = {
        "version": 1,
        "blocks": [
            {"type": "paragraph", "content": [{"type": "text", "text": "x" * 100}]}
            for _ in range(10)
        ],
    }
    encoded = _baseline_prompt(document, max_bytes=250)
    decoded = __import__("json").loads(encoded)
    assert decoded["truncated"] is True
    assert len(encoded) <= 250


def test_hybrid_baseline_prompt_bounds_oversized_metadata_and_marker() -> None:
    document = {
        "version": 1,
        "title": "x" * 1_000,
        "blocks": [
            {"type": "paragraph", "content": [{"type": "text", "text": "y" * 100}]}
            for _ in range(10)
        ],
    }
    encoded = _baseline_prompt(document, max_bytes=180)
    assert len(encoded) <= 180
    assert __import__("json").loads(encoded)["truncated"] is True

    metadata_only = _baseline_prompt(
        {"version": 1, "title": "x" * 1_000, "blocks": []}, max_bytes=80
    )
    assert __import__("json").loads(metadata_only) == {
        "version": 1,
        "blocks": [],
        "truncated": True,
    }


def test_hybrid_baseline_prompt_budget_counts_utf8_bytes() -> None:
    document = {
        "version": 1,
        "blocks": [{"type": "paragraph", "content": [{"type": "text", "text": "é" * 100}]}],
    }
    encoded = _baseline_prompt(document, max_bytes=100)
    assert len(encoded.encode("utf-8")) <= 100
    assert __import__("json").loads(encoded)["truncated"] is True


def test_hybrid_supplies_pdf_link_destinations_as_evidence(tmp_path: Path) -> None:
    pdf = tmp_path / "linked.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((20, 30), "linked evidence")
    page.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": pymupdf.Rect(20, 18, 100, 34),
            "uri": "https://example.com/docs",
        }
    )
    document.save(pdf)
    document.close()

    options = ConversionOptions(mode="hybrid", api_key="x")
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=EMPTY) as transcribe:
        convert(pdf, options)
    context = transcribe.call_args.kwargs["context"]
    assert 'URLs=["https://example.com/docs"]' in context


def test_hybrid_can_use_codex_cli_provider(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    options = ConversionOptions(mode="hybrid", provider="codex-cli", model="cli-model")
    with patch("pdf_to_carve.pipeline.transcribe_images_codex", return_value=EMPTY) as transcribe:
        result = convert(pdf, options)
    assert result.mode == "hybrid"
    assert transcribe.call_args.kwargs["model"] == "cli-model"


def test_hybrid_can_use_claude_cli_provider_with_provider_default_model(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    options = ConversionOptions(mode="hybrid", provider="claude-cli")
    with patch("pdf_to_carve.pipeline.transcribe_images_claude", return_value=EMPTY) as transcribe:
        result = convert(pdf, options)
    assert result.mode == "hybrid"
    assert transcribe.call_args.kwargs["model"] == "sonnet"


def test_pymupdf_remains_an_explicit_compatibility_backend(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    result = convert(pdf, ConversionOptions(mode="text", pdf_backend="pymupdf"))
    assert result.mode == "text"
    assert "searchable evidence" in result.source


def test_text_mode_returns_an_empty_document_for_a_blank_page(tmp_path: Path) -> None:
    pdf = tmp_path / "blank.pdf"
    document = pymupdf.open()
    document.new_page()
    document.save(pdf)
    document.close()

    result = convert(pdf, ConversionOptions(mode="text"))

    assert result.source == ""
    assert result.document.blocks == ()


def test_auto_routes_an_image_only_pdf_to_vision(tmp_path: Path) -> None:
    pdf = tmp_path / "scan.pdf"
    document = pymupdf.open()
    page = document.new_page(width=200, height=100)
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 100), False)
    pixmap.clear_with(0xFFFFFF)
    page.insert_image(page.rect, pixmap=pixmap)
    document.save(pdf)
    document.close()

    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=EMPTY) as transcribe:
        result = convert(pdf, ConversionOptions(mode="auto", api_key="x"))

    assert result.mode == "vision"
    transcribe.assert_called_once()


def test_unknown_pdf_backend_fails_closed(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    with pytest.raises(ValueError, match="unsupported PDF backend"):
        convert(pdf, ConversionOptions(mode="text", pdf_backend="unknown"))  # type: ignore[arg-type]


def test_vision_page_limit_is_enforced_before_request(tmp_path: Path) -> None:
    pdf = tmp_path / "long.pdf"
    _pdf(pdf, pages=2)
    with pytest.raises(ValueError, match="maximum is 1"):
        convert(pdf, ConversionOptions(mode="vision", max_pages=1, api_key="x"))


@pytest.mark.parametrize("dpi", [71, 401])
def test_vision_dpi_is_bounded(tmp_path: Path, dpi: int) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    with pytest.raises(ValueError, match="dpi"):
        convert(pdf, ConversionOptions(mode="vision", dpi=dpi, api_key="x"))


def test_hybrid_rejects_image_input(tmp_path: Path) -> None:
    image = tmp_path / "page.png"
    image.write_bytes(b"png")
    with pytest.raises(ValueError, match="PDF input only"):
        convert(image, ConversionOptions(mode="hybrid", api_key="x"))


def test_input_size_limit_is_enforced(tmp_path: Path) -> None:
    image = tmp_path / "page.png"
    image.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match="1 MiB"):
        convert(image, ConversionOptions(mode="vision", max_input_mb=1, api_key="x"))


def test_invalid_library_options_fail_before_extraction(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    _pdf(pdf)
    with pytest.raises(ValueError, match="unsupported conversion mode"):
        convert(pdf, ConversionOptions(mode="unknown"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="text_threshold"):
        convert(pdf, ConversionOptions(text_threshold=float("nan")))


def test_invalid_provider_output_is_not_cached(tmp_path: Path) -> None:
    pdf = tmp_path / "sample.pdf"
    cache = tmp_path / "cache"
    _pdf(pdf)
    invalid = {"version": 1, "blocks": [{"type": "unknown"}]}
    with (
        patch("pdf_to_carve.pipeline.transcribe_images", return_value=invalid),
        pytest.raises(DocumentError),
    ):
        convert(pdf, ConversionOptions(mode="vision", api_key="x", cache_dir=cache))
    assert not list(cache.glob("*.json"))


def test_official_check_resolves_a_path_command_and_closes_source_before_running(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "carve"
    executable.write_text("")

    def run(command, **_kwargs):
        assert command[0] == str(executable)
        assert Path(command[-1]).read_text(encoding="utf-8") == "Text\n"
        return type("Completed", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    with (
        patch("pdf_to_carve.pipeline.shutil.which", return_value=str(executable)) as which,
        patch("pdf_to_carve.pipeline.subprocess.run", side_effect=run) as invoked,
    ):
        assert _official_check("Text\n", "carve") == ()
    which.assert_called_once_with("carve")
    assert invoked.call_count == 2


def _bold_rows(path: Path, *rows: list[tuple[int, str]], scale: int = 1) -> dict[str, Any]:
    """Write rows of bold texts below plain ones; return a chart block for them."""
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    for name in ("hebo", "helv"):
        page.insert_font(fontname=name)
    font = f"{11 // scale} Tf {scale} 0 0 {scale}"
    # The plain lines keep the usual text size of the page at 11.
    plain = ["one", "two", "three", "four", "five", "Sales"]
    commands = [
        f"BT /helv 11 Tf 60 {690 - 30 * index} Td ({text}) Tj ET"
        for index, text in enumerate(plain)
    ]
    for index, row in enumerate(rows):
        for x, text in row:
            commands.append(f"BT /hebo {font} {x} {500 - 40 * index} Tm ({text}) Tj ET")
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(xref, "\n".join(commands).encode())
    page.set_contents(xref)
    document.save(path)
    document.close()
    data = {"labels": ["May 1", "May 2"], "datasets": [{"label": "Sales", "data": [10, 20]}]}
    source = json.dumps({"type": "bar", "data": data})
    return {"type": "code_block", "language": "chart", "text": source}


def _hybrid_blocks(pdf: Path, block: dict[str, Any]) -> list[dict[str, Any]]:
    provenance = [{"block": 0, "page": 1, "bbox": [0, 0, 600, 800], "confidence": 0.9}]
    answer = {"version": 1, "blocks": [block], "provenance": provenance}
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=answer):
        result = convert(pdf, ConversionOptions(mode="hybrid", api_key="x"))
    return document_to_json(result.document)["blocks"]


def test_bold_numbered_labels_and_values_in_columns_make_a_chart(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    chart = _bold_rows(pdf, [(60, "May 1"), (200, "10")], [(60, "May 2"), (200, "20")])
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]
    text = convert(pdf, ConversionOptions(mode="text"))
    assert text.source.endswith("five\n\nSales\n\n*May 1* *10*\n\n*May 2* *20*\n")


@pytest.mark.parametrize(("scale", "x"), [(1, 93), (11, 93), (11, 102)])
def test_bold_labels_a_word_space_from_the_values_stay_text(
    tmp_path: Path, scale: int, x: int
) -> None:
    pdf = tmp_path / "chart.pdf"
    chart = _bold_rows(pdf, [(60, "May 1"), (x, "10")], [(60, "May 2"), (x, "20")], scale=scale)
    blocks = _hybrid_blocks(pdf, chart)
    assert [block["type"] for block in blocks] == ["paragraph"] * 8
    assert [node["type"] for node in blocks[-1]["content"]] == ["strong", "text", "strong"]


def test_a_label_does_not_reach_across_a_column_gap(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [[(60, "May"), (200, day), (300, value)] for day, value in (("1", "10"), ("2", "20"))]
    chart = _bold_rows(pdf, *rows)
    assert chart not in _hybrid_blocks(pdf, chart)


def test_a_number_drawn_late_beside_a_label_is_no_column_gap(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [
        [(60, "May 1"), (300, "10"), (94, "14")],
        [(60, "May 2"), (300, "20"), (94, "17")],
    ]
    chart = _bold_rows(pdf, *rows)
    data = json.loads(chart["text"])
    data["data"]["datasets"].append({"label": "Cost", "data": [14, 17]})
    chart["text"] = json.dumps(data)
    blocks = _hybrid_blocks(pdf, chart)
    empty = {"type": "text", "text": ""}
    assert all(empty not in block["content"] for block in blocks)


def test_a_scaled_font_keeps_its_column_gap(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [[(60, "May 1"), (200, "10")], [(60, "May 2"), (200, "20")]]
    chart = _bold_rows(pdf, *rows, scale=11)
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]
