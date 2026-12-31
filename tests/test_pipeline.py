import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymupdf
import pytest
from jsonschema import validate

from pdf_to_carve import pdfium_backend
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


Placed = tuple[float, str]
UPRIGHT = "11 Tf 1 0 0 1"


def _bold(x: float, y: float, text: str, font: str = UPRIGHT) -> str:
    return f"BT /hebo {font} {x} {y} Tm ({text}) Tj ET"


def _rows(*rows: list[Placed], font: str = UPRIGHT) -> list[str]:
    return [_bold(x, 500 - 40 * i, text, font) for i, row in enumerate(rows) for x, text in row]


def _chart_pdf(path: Path, commands: list[str], forms: dict[str, str] | None = None) -> None:
    """Write bold texts below plain ones, which keep the usual text size at 11."""
    plain = ["one", "two", "three", "four", "five", "Sales"]
    commands = [
        f"BT /helv 11 Tf 60 {690 - 30 * index} Td ({text}) Tj ET"
        for index, text in enumerate(plain)
    ] + commands
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    fonts = {name: page.insert_font(fontname=name) for name in ("hebo", "helv", "cour")}
    names = " ".join(f"/{name} {xref} 0 R" for name, xref in fonts.items())
    objects = []
    for name, content in (forms or {}).items():
        xref = document.get_new_xref()
        form = f"/Type/XObject/Subtype/Form/BBox[-999 -999 999 999]/Resources<</Font<<{names}>>>>"
        document.update_object(xref, f"<<{form}>>")
        document.update_stream(xref, content.encode())
        objects.append(f"/{name} {xref} 0 R")
    resources = f"<</Font<<{names}>>/XObject<<{' '.join(objects)}>>>>"
    document.xref_set_key(page.xref, "Resources", resources)
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(xref, "\n".join(commands).encode())
    page.set_contents(xref)
    document.save(path)
    document.close()


def _chart(**series: list[int]) -> dict[str, Any]:
    datasets = [{"label": name, "data": values} for name, values in series.items()]
    data = {"labels": ["May 1", "May 2"], "datasets": datasets}
    source = json.dumps({"type": "bar", "data": data})
    return {"type": "code_block", "language": "chart", "text": source}


def _hybrid_blocks(pdf: Path, block: dict[str, Any]) -> list[dict[str, Any]]:
    provenance = [{"block": 0, "page": 1, "bbox": [0, 0, 600, 800], "confidence": 0.9}]
    answer = {"version": 1, "blocks": [block], "provenance": provenance}
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=answer):
        result = convert(pdf, ConversionOptions(mode="hybrid", api_key="x"))
    return document_to_json(result.document)["blocks"]


COLUMNS: list[list[Placed]] = [[(60, "May 1"), (200, "10")], [(60, "May 2"), (200, "20")]]


@pytest.mark.parametrize("font", [UPRIGHT, "1 Tf 11 0 0 11", "-11 Tf -1 0 0 -1"])
def test_bold_numbered_labels_and_values_in_columns_make_a_chart(tmp_path: Path, font: str) -> None:
    pdf = tmp_path / "chart.pdf"
    _chart_pdf(pdf, _rows(*COLUMNS, font=font))
    assert _hybrid_blocks(pdf, _chart(Sales=[10, 20]))[5:] == [_chart(Sales=[10, 20])]
    text = convert(pdf, ConversionOptions(mode="text"))
    assert text.source.endswith("five\n\nSales\n\n*May 1* *10*\n\n*May 2* *20*\n")


@pytest.mark.parametrize(
    ("font", "x"),
    [
        (UPRIGHT, 93),
        ("1 Tf 11 0 0 11", 93),
        ("1 Tf 11 0 0 11", 102),
        ("-11 Tf -1 0 0 -1", 93),
        ("11 Tf 7 Tc 1 0 0 1", 135),
    ],
)
def test_bold_labels_a_word_space_from_the_values_stay_text(
    tmp_path: Path, font: str, x: int
) -> None:
    pdf = tmp_path / "chart.pdf"
    rows: list[list[Placed]] = [[(60, "May 1"), (x, "10")], [(60, "May 2"), (x, "20")]]
    _chart_pdf(pdf, _rows(*rows, font=font))
    blocks = _hybrid_blocks(pdf, _chart(Sales=[10, 20]))
    assert [block["type"] for block in blocks] == ["paragraph"] * 8
    assert {"type": "text", "text": ""} not in blocks[-1]["content"]


def test_a_label_does_not_reach_across_a_column_gap(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows: list[list[Placed]] = [
        [(60, "May"), (200, day), (300, value)] for day, value in (("1", "10"), ("2", "20"))
    ]
    _chart_pdf(pdf, _rows(*rows))
    assert _chart(Sales=[10, 20]) not in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


@pytest.mark.parametrize("late", [False, True])
def test_a_number_drawn_late_beside_a_label_leaves_no_column_gap(
    tmp_path: Path, late: bool
) -> None:
    pdf = tmp_path / "chart.pdf"
    near = [_bold(94, 500, "14"), _bold(94, 460, "17")]
    first, second = _rows(*COLUMNS)[:2], _rows(*COLUMNS)[2:]
    commands = [*first, *second, *near] if late else [*first, near[0], *second, near[1]]
    _chart_pdf(pdf, commands)
    chart = _chart(Sales=[10, 20]) if late else _chart(Sales=[10, 20], Cost=[14, 17])
    assert chart not in _hybrid_blocks(pdf, chart)


@pytest.mark.parametrize(("shift", "accepted"), [(-107, False), (50, True)])
def test_a_form_counts_where_the_page_puts_it(tmp_path: Path, shift: int, accepted: bool) -> None:
    pdf = tmp_path / "chart.pdf"
    forms, commands = {}, []
    for index, (label, value) in enumerate(COLUMNS):
        y = 500 - 40 * index
        forms[f"V{index}"] = _bold(value[0], y, value[1])
        commands += [_bold(label[0], y, label[1]), f"q 1 0 0 1 {shift} 0 cm /V{index} Do Q"]
    _chart_pdf(pdf, commands, forms)
    chart = _chart(Sales=[10, 20])
    assert (chart in _hybrid_blocks(pdf, chart)) is accepted


@pytest.mark.parametrize("x", [47, 131, 212.23])
def test_a_number_drawn_late_that_touches_a_column_leaves_no_gap(tmp_path: Path, x: float) -> None:
    pdf = tmp_path / "chart.pdf"
    _chart_pdf(pdf, [*_rows(*COLUMNS), _bold(x, 500, "0"), _bold(x, 460, "0")])
    assert _chart(Sales=[10, 20]) not in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


@pytest.mark.parametrize("spacing", [2.2, 3.3, 5, 7])
def test_a_number_a_spaced_word_space_beside_a_value_leaves_no_gap(
    tmp_path: Path, spacing: float
) -> None:
    pdf = tmp_path / "chart.pdf"
    font = f"11 Tf {spacing} Tc 1 0 0 1"
    late = round(200 + 11 * (0.278 + 2 * 0.556) + 3 * spacing, 2)
    rows = _rows(*COLUMNS, font=font)
    _chart_pdf(pdf, rows)
    assert _chart(Sales=[10, 20]) in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))
    _chart_pdf(pdf, [*rows, _bold(late, 500, "14", font), _bold(late, 460, "14", font)])
    assert _chart(Sales=[10, 20]) not in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


def test_a_small_raised_number_drawn_late_stands_in_the_gap(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows: list[list[Placed]] = [[(60, "May 1"), (158.6, "10")], [(60, "May 2"), (158.6, "20")]]
    raised = [_bold(132.2, y + 8.8, "14", "12.1 Tf 1 0 0 1") for y in (500, 460)]
    _chart_pdf(pdf, _rows(*rows, font="22 Tf 1 0 0 1") + raised)
    assert _chart(Sales=[10, 20]) not in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


def test_text_between_the_lines_of_a_far_column_leaves_the_gaps(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [_bold(x, 500 - 10 * i, text) for i, row in enumerate(COLUMNS) for x, text in row]
    _chart_pdf(pdf, [*rows, _bold(460, 494.5, "Note")])
    assert _chart(Sales=[10, 20]) in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


@pytest.mark.parametrize(
    "beside",
    [
        ["BT /helv 9 Tf 0 1 -1 0 50 450 Tm (Month of sale) Tj ET"],
        [_bold(224, 500, "North"), _bold(224, 460, "South")],
    ],
)
def test_text_a_little_outside_the_columns_leaves_the_gaps(
    tmp_path: Path, beside: list[str]
) -> None:
    pdf = tmp_path / "chart.pdf"
    _chart_pdf(pdf, _rows(*COLUMNS) + beside)
    assert _chart(Sales=[10, 20]) in _hybrid_blocks(pdf, _chart(Sales=[10, 20]))


def test_two_series_in_columns_make_a_chart(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [[*COLUMNS[0], (225.0, "14")], [*COLUMNS[1], (225.0, "17")]]
    _chart_pdf(pdf, [_bold(100, 540, "Cost"), *_rows(*rows)])
    chart = _chart(Sales=[10, 20], Cost=[14, 17])
    assert chart in _hybrid_blocks(pdf, chart)


@pytest.mark.parametrize("edge", [float("inf"), float("nan")])
def test_text_of_endless_size_leaves_no_column_gap(edge: float) -> None:
    def item(place: list[float]) -> dict[str, Any]:
        return {"text": "May 1", "runs": [{"em": 11.0, "place": place}]}

    label, value = item([60, 500, 90, 508]), item([200, 500, 212, 508])
    endless = item([-edge, -edge, edge, edge])
    places = pdfium_backend._Places([endless, label, value])
    assert pdfium_backend._column_gap([label, value], 1, places, 11.0)
    assert not pdfium_backend._column_gap([label, endless], 1, places, 11.0)
    assert not pdfium_backend._column_gap([endless, value], 1, places, 11.0)


def _line(y: int, texts: str, font: str = "/helv 11 Tf") -> str:
    return f"BT {font} 60 {y} Td {texts} ET"


@pytest.mark.parametrize("font", ["/helv 11 Tf", "/hebo 11 Tf", "/helv 11 Tf 2 Tc"])
@pytest.mark.parametrize("texts", ["[(May) -10000 ({})] TJ", "(May                       {}) Tj"])
def test_a_label_does_not_reach_across_a_gap_in_one_text(
    tmp_path: Path, font: str, texts: str
) -> None:
    pdf = tmp_path / "chart.pdf"
    labels = [_line(y, texts.format(day), font) for y, day in ((500, 1), (460, 2))]
    values = [_bold(300, 500, "10"), _bold(300, 460, "20")]
    _chart_pdf(pdf, [labels[0], values[0], labels[1], values[1]])
    chart = _chart(Sales=[10, 20])
    assert chart not in _hybrid_blocks(pdf, chart)
    label = "*May {}*" if "hebo" in font else "May {}"
    text = convert(pdf, ConversionOptions(mode="text")).source
    assert text.endswith(f"\n\nSales\n\n{label.format(1)} *10*\n\n{label.format(2)} *20*\n")


@pytest.mark.parametrize("texts", ["(May {}) Tj", "[(May) -900 ({})] TJ"])
@pytest.mark.parametrize("spacing", [0, 2, 7])
def test_a_label_keeps_its_word_space_in_one_text(tmp_path: Path, texts: str, spacing: int) -> None:
    pdf = tmp_path / "chart.pdf"
    font = f"/helv 11 Tf {spacing} Tc"
    labels = [_line(y, texts.format(day), font) for y, day in ((500, 1), (460, 2))]
    values = [_bold(300, 500, "10"), _bold(300, 460, "20")]
    _chart_pdf(pdf, [labels[0], values[0], labels[1], values[1]])
    chart = _chart(Sales=[10, 20])
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]


def test_a_gap_in_one_text_sets_a_label_apart_from_its_value(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    rows = [_line(500, "[(May 1) -9000 (10)] TJ"), _line(460, "[(May 2) -9000 (20)] TJ")]
    _chart_pdf(pdf, rows)
    chart = _chart(Sales=[10, 20])
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]


def test_a_gap_after_a_list_marker_leaves_the_item(tmp_path: Path) -> None:
    pdf = tmp_path / "list.pdf"
    rows = [_line(500 - 20 * n, f"[({n}.) -3000 (Item) -3000 ({n}0)] TJ") for n in (1, 2)]
    _chart_pdf(pdf, rows)
    text = convert(pdf, ConversionOptions(mode="text")).source
    assert text.endswith("\n\n1. Item 10\n2. Item 20\n")


SCALED = "22 Tf .5 0 0 .5"


@pytest.mark.parametrize("drawing", ["form", "nested", "scaled form", "scaled text"])
def test_the_page_decides_which_texts_belong_together(tmp_path: Path, drawing: str) -> None:
    pdf = tmp_path / "chart.pdf"
    forms, commands = {}, []
    for index, (label, value) in enumerate(COLUMNS):
        y = 500 - 40 * index
        if drawing == "scaled text":
            commands += [_bold(60, y, label[1], SCALED), _bold(110, y, value[1], SCALED)]
            continue
        place = "1 0 0 1 107 0 cm"
        forms[f"V{index}"] = _bold(93, y, value[1])
        if drawing == "nested":
            place = "1 0 0 1 50 0 cm"
            forms[f"V{index}"] = f"q 1 0 0 1 57 0 cm {_bold(93, y, value[1])} Q"
        elif drawing == "scaled form":
            place = f".5 0 0 .5 200 {y} cm"
            forms[f"V{index}"] = _bold(0, 0, value[1], "22 Tf 1 0 0 1")
        commands += [_bold(60, y, label[1]), f"q {place} /V{index} Do Q"]
    _chart_pdf(pdf, commands, forms)
    chart = _chart(Sales=[10, 20])
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]
    text = convert(pdf, ConversionOptions(mode="text")).source
    assert text.endswith("\n\nSales\n\n*May 1* *10*\n\n*May 2* *20*\n")


def test_a_line_in_a_form_underlines_the_text_above_it(tmp_path: Path) -> None:
    pdf = tmp_path / "form.pdf"
    line = f"{_line(100, '(Read this now) Tj')} 60 98 70 .6 re f"
    _chart_pdf(pdf, ["q 1 0 0 1 100 300 cm /F Do Q"], {"F": line})
    text = convert(pdf, ConversionOptions(mode="text")).source
    assert text.endswith("\n\n{_Read this now_}\n")


def test_a_list_printed_by_a_browser_stays_a_list(tmp_path: Path) -> None:
    pdf = tmp_path / "list.pdf"
    scale = 0.75
    size = 9 / scale
    items = [f"1 0 0 1 {72 / scale} {y / scale} Tm (Item) Tj" for y in (500, 485, 470)]
    start = f"1 0 0 1 {60 / scale} {520 / scale} Tm (Things) Tj"
    plain = [f"1 0 0 1 {60 / scale} {y / scale} Tm (Text) Tj" for y in range(440, 240, -20)]
    content = " ".join([start, *items, *plain])
    _chart_pdf(pdf, [f"q {scale} 0 0 {scale} 0 0 cm BT /helv {size} Tf {content} ET Q"])
    text = convert(pdf, ConversionOptions(mode="text")).source
    assert "\n\n- Item\n- Item\n- Item\n\n" in text


@pytest.mark.parametrize("mode", ["text", "hybrid"])
def test_a_word_split_at_a_line_end_keeps_its_hyphen(tmp_path: Path, mode: str) -> None:
    pdf = tmp_path / "hyphen.pdf"
    _chart_pdf(pdf, [_line(500, "(A well-) Tj"), _line(487, "(known problem) Tj")])
    answer = {"version": 1, "blocks": []}
    with patch("pdf_to_carve.pipeline.transcribe_images", return_value=answer) as asked:
        result = convert(pdf, ConversionOptions(mode=mode, api_key="x"))
    assert result.source.endswith("\n\nA well-known problem\n")
    assert not result.document.diagnostics
    if mode == "hybrid":
        assert "\x02" not in asked.call_args.kwargs["context"]


@pytest.mark.parametrize("backend", ["pdfium", "pymupdf"])
def test_a_glyph_without_a_character_does_not_stop_the_conversion(
    tmp_path: Path, backend: str
) -> None:
    pdf = tmp_path / "glyphs.pdf"
    _chart_pdf(pdf, [_line(500, r"(Code \002 and \033 here) Tj")])
    result = convert(pdf, ConversionOptions(mode="text", pdf_backend=backend))
    assert result.source.endswith(
        "Code \N{REPLACEMENT CHARACTER} and \N{REPLACEMENT CHARACTER} here\n"
    )
    assert "U+FFFD" in str(result.document.diagnostics)


@pytest.mark.parametrize("empty", [0, 1])
def test_a_spanning_table_keeps_a_cell_without_text(tmp_path: Path, empty: int) -> None:
    pdf = tmp_path / "table.pdf"
    texts = [["", "10"], ["North", ""]][empty]
    cells = [
        (60, 500, 100, "Region"),
        (160, 500, 100, "Sales"),
        (60, 470, 200, "All regions"),
        (60, 440, 100, texts[0]),
        (160, 440, 100, texts[1]),
        (60, 410, 100, "South"),
        (160, 410, 100, "5"),
    ]
    commands = [f"{x} {y} {width} 30 re S" for x, y, width, _ in cells]
    commands += [
        f"BT /helv 11 Tf {x + 10} {y + 10} Td ({text}) Tj ET" for x, y, _, text in cells if text
    ]
    _chart_pdf(pdf, commands)
    result = convert(pdf, ConversionOptions(mode="text"))
    (table,) = [
        block for block in document_to_json(result.document)["blocks"] if block["type"] == "table"
    ]
    row = [
        cell.get("content", cell) if isinstance(cell, dict) else cell for cell in table["rows"][1]
    ]
    assert row == [[{"type": "text", "text": text}] if text else [] for text in texts]
    assert len(table["rows"]) == 3


@pytest.mark.parametrize(
    ("texts", "value", "late"),
    [
        ("[(May) -9000 ({0})] TJ", True, 120),
        ("[(May) -9000 ({0})] TJ", True, 189),
        ("[(May {0}) -9000 ({0}0)] TJ", False, 120),
        ("[(May {0}) -9000 ({0}0)] TJ", False, 204),
    ],
)
def test_a_number_in_or_beside_a_gap_of_one_text_leaves_no_chart(
    tmp_path: Path, texts: str, value: bool, late: int
) -> None:
    pdf = tmp_path / "chart.pdf"
    commands = []
    for y, day in ((500, 1), (460, 2)):
        commands += [_line(y, texts.format(day))]
        commands += [_bold(300, y, f"{day}0")] if value else []
    _chart_pdf(pdf, [*commands, _bold(late, 500, "7"), _bold(late, 460, "7")])
    chart = _chart(Sales=[10, 20])
    assert chart not in _hybrid_blocks(pdf, chart)


def test_words_of_one_spaced_letter_stay_one_label(tmp_path: Path) -> None:
    pdf = tmp_path / "chart.pdf"
    font = "/helv 11 Tf 7 Tc"
    labels = [_line(500, "(A 1) Tj", font), _line(460, "(A 2) Tj", font)]
    values = [_bold(300, 500, "10"), _bold(300, 460, "20")]
    _chart_pdf(pdf, [labels[0], values[0], labels[1], values[1]])
    chart = _chart(Sales=[10, 20])
    chart["text"] = chart["text"].replace("May", "A")
    assert _hybrid_blocks(pdf, chart)[5:] == [chart]


@pytest.mark.parametrize("scale", [0.75, 0.5])
def test_texts_of_another_scale_keep_the_word_spaces(tmp_path: Path, scale: float) -> None:
    pdf = tmp_path / "mixed.pdf"
    font = f"{11 / scale} Tf {scale} 0 0 {scale}"
    other = [_bold(60, 400 - 25 * index, "Text", font) for index in range(11)]
    _chart_pdf(pdf, [_bold(60, 500, "Test"), _bold(86, 500, "body"), *other])
    assert "*Test* *body*" in convert(pdf, ConversionOptions(mode="text")).source


def _printed(y: int, gap: float, *texts: str) -> str:
    """Return a line of a browser, which prints at 0.75, with a gap between its texts.

    The gap is a share of the font size and comes on top of the margins of the letters.
    """
    x, commands = 100.0, []
    for text in texts:
        commands.append(f"1 0 0 1 {x} {y} Tm ({text}) Tj")
        x += pymupdf.get_text_length(text, "cour", 12) + gap * 12
    return f"q .75 0 0 .75 0 0 cm BT /cour 12 Tf {' '.join(commands)} ET Q"


@pytest.mark.parametrize(
    ("texts", "gap", "line"),
    [
        (("this.path", ".join"), 0, "this.path.join"),
        (("carve", ".", "md"), 0, "carve.md"),
        (("use", "Tabs"), 0.17, "use Tabs"),
        (("at 5", "V"), 0.17, "at 5 V"),
        (("5", "V"), 0.17, "5 V"),
        (("two passes:", "one"), 0.6, "two passes: one"),
    ],
)
def test_a_browser_text_has_a_space_only_where_the_page_shows_one(
    tmp_path: Path, texts: tuple[str, ...], gap: float, line: str
) -> None:
    pdf = tmp_path / "printed.pdf"
    _chart_pdf(pdf, [_printed(600 - 30 * n, gap, *texts) for n in range(9)])
    assert line in convert(pdf, ConversionOptions(mode="text")).source


@pytest.mark.parametrize("scale", [1, 0.75, 0.5])
def test_the_margins_of_quotes_and_brackets_in_code_are_no_spaces(
    tmp_path: Path, scale: float
) -> None:
    pdf = tmp_path / "code.pdf"
    x, commands = 100.0, []
    for text in ("$all->find(", "'all'", ", [", "'limit'", "])"):
        advance = pymupdf.get_text_length(text, "cour", 12)
        escaped = re.sub(r"([()])", r"\\\1", text)
        commands.append(f"1 0 0 1 {x} {{0}} Tm ({escaped}) Tj")
        x += advance
    line = f"q {scale} 0 0 {scale} 0 0 cm BT /cour 12 Tf {' '.join(commands)} ET Q"
    _chart_pdf(pdf, [line.format(600 - 30 * n) for n in range(5)])
    source = convert(pdf, ConversionOptions(mode="text")).source
    assert "find('all', ['limit'])" in source


@pytest.mark.parametrize(
    ("font", "words", "space"),
    [("helv", ["5", "4", "3", "2", "1"], 0.278), ("hebo", ["main", "idea"], 0.15)],
)
def test_narrow_spaces_at_full_size_stay(
    tmp_path: Path, font: str, words: list[str], space: float
) -> None:
    pdf = tmp_path / "narrow.pdf"
    document = pymupdf.open()
    page = document.new_page()
    x = 100.0
    for word in words:
        page.insert_text((x, 100), word, fontname=font, fontsize=12)
        x += pymupdf.get_text_length(word, font, 12) + space * 12
    document.save(pdf)
    source = convert(pdf, ConversionOptions(mode="text")).source
    assert " ".join(words) in source.replace("*", "")


def test_a_blank_cell_of_compressed_code_stays(tmp_path: Path) -> None:
    pdf = tmp_path / "narrow-code.pdf"
    letters = "BT /cour 12 Tf 0.5 0 0 1 100 {0} Tm (A) Tj 0.5 0 0 1 107.2 {0} Tm (B) Tj ET"
    _chart_pdf(pdf, [letters.format(600 - 30 * n) for n in range(5)])
    assert "A B" in convert(pdf, ConversionOptions(mode="text")).source


@pytest.mark.parametrize(("first", "gap", "text"), [("2", 0.2, "23 23"), ("2 ", 0.278, "2 3 2 3")])
def test_digits_of_a_browser_are_apart_only_with_a_space(
    tmp_path: Path, first: str, gap: float, text: str
) -> None:
    pdf = tmp_path / "digits.pdf"
    second = 100 + pymupdf.get_text_length("2", "helv", 12) + gap * 12
    digits = f"1 0 0 1 100 {{0}} Tm ({first}) Tj 1 0 0 1 {{1}} {{0}} Tm (3) Tj"
    line = f"q .75 0 0 .75 0 0 cm BT /helv 12 Tf {digits} ET Q"
    _chart_pdf(pdf, [line.format(y, second) for y in range(300, 600, 30)])
    assert text in convert(pdf, ConversionOptions(mode="text")).source


def test_an_unscaled_page_beside_pages_of_a_browser_keeps_its_spaces(tmp_path: Path) -> None:
    pdf = tmp_path / "mixed.pdf"
    _chart_pdf(pdf, ["BT /cour 9 Tf 1 0 0 1 75 450 Tm (use) Tj 1 0 0 1 92.73 450 Tm (Tabs) Tj ET"])
    printed = tmp_path / "printed.pdf"
    _chart_pdf(printed, [_printed(600 - 15 * n, 0, "Plain") for n in range(30)])
    with pymupdf.open(pdf) as document, pymupdf.open(printed) as other:
        document.insert_pdf(other)
        document.saveIncr()
    assert "use Tabs" in convert(pdf, ConversionOptions(mode="text")).source


@pytest.mark.parametrize("stretch", [125, 140])
def test_stretched_text_keeps_its_size(tmp_path: Path, stretch: int) -> None:
    pdf = tmp_path / "wide.pdf"
    wide = f"/hebo 11 Tf {stretch} Tz (Wide) Tj 100 Tz /helv 11 Tf ( text) Tj"
    _chart_pdf(pdf, [f"BT 60 500 Td {wide} ET"])
    source = convert(pdf, ConversionOptions(mode="text")).source
    assert source.endswith("\n\n*Wide* text\n")


def test_a_figure_that_a_form_puts_outside_the_page_is_no_image(tmp_path: Path) -> None:
    pdf = tmp_path / "outside.pdf"
    boxes = ["20 300 300 200 re S", *(f"{30 + 50 * n} 350 40 40 re S" for n in range(5))]
    form = " ".join([*boxes, _bold(40, 360, "Plan"), _bold(100, 360, "Build")])
    for shift, images in ((0, 1), (700, 0)):
        _chart_pdf(pdf, [f"q 1 0 0 1 {shift} 0 cm /F Do Q"], {"F": form})
        assets = tmp_path / f"assets{shift}"
        convert(pdf, ConversionOptions(mode="text", assets_dir=assets))
        assert len(list(assets.iterdir())) == images


@pytest.mark.parametrize("code", ["034", "037"])
def test_a_glyph_without_a_character_at_the_edge_is_reported(tmp_path: Path, code: str) -> None:
    pdf = tmp_path / "glyphs.pdf"
    _chart_pdf(pdf, [_line(500, rf"(Total \{code}) Tj")])
    result = convert(pdf, ConversionOptions(mode="text"))
    assert result.source.endswith("Total \N{REPLACEMENT CHARACTER}\n")
    assert "U+FFFD" in str(result.document.diagnostics)


def test_a_slant_does_not_make_a_heading_larger(tmp_path: Path) -> None:
    pdf = tmp_path / "slant.pdf"
    fonts = ["18 Tf 1 0 0 1", "18 Tf 1 0 .25 1", "18 Tf 1 0 0 1"]
    _chart_pdf(pdf, [_bold(60, 500 - 40 * n, "Part", font) for n, font in enumerate(fonts)])
    source = convert(pdf, ConversionOptions(mode="text")).source
    assert source.endswith("\n\n= Part\n\n= Part\n\n= Part\n")


def test_a_list_of_a_browser_with_wide_markers_is_no_table(tmp_path: Path) -> None:
    pdf = tmp_path / "list.pdf"
    texts = " ".join(
        f"1 0 0 1 60 {600 - 16 * n} Tm ({n}.) Tj 1 0 0 1 90 {600 - 16 * n} Tm (Item) Tj"
        for n in (1, 2, 3)
    )
    plain = " ".join(f"1 0 0 1 60 {500 - 30 * n} Tm (Text) Tj" for n in range(8))
    _chart_pdf(pdf, [f"q .75 0 0 .75 0 0 cm BT /helv 16 Tf {texts} {plain} ET Q"])
    source = convert(pdf, ConversionOptions(mode="text")).source
    assert "\n\n1. Item\n2. Item\n3. Item\n\n" in source


@pytest.mark.parametrize("form", [False, True])
def test_text_over_a_background_image_stays(tmp_path: Path, form: bool) -> None:
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    pixels = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4))
    if form:
        source = pymupdf.open()
        source.new_page(width=600, height=800).insert_image(page.rect, pixmap=pixels)
        page.show_pdf_page(page.rect, source)
    else:
        page.insert_image(page.rect, pixmap=pixels)
    page.insert_text((60, 300), "Important text")
    pdf = tmp_path / "background.pdf"
    document.save(pdf)
    options = ConversionOptions(mode="text", assets_dir=tmp_path / "assets")
    source = convert(pdf, options).source
    assert "Important text" in source and "-raster-" in source


def test_a_frame_around_the_page_is_no_figure(tmp_path: Path) -> None:
    pdf = tmp_path / "frame.pdf"
    boxes = ["0 0 600 800 re S", *(f"{60 + 50 * n} 100 40 40 re S" for n in range(5))]
    _chart_pdf(pdf, boxes)
    source = convert(pdf, ConversionOptions(mode="text", assets_dir=tmp_path / "assets")).source
    assert source.endswith("one\n\ntwo\n\nthree\n\nfour\n\nfive\n\nSales\n")
