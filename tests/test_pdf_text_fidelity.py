"""Text, notes, tables and references a PDF states must reach the Carve output."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from PIL import Image

from pdf_to_carve.cli import main
from pdf_to_carve.pdfium_backend import _asset_source, _caption_key
from pdf_to_carve.pipeline import (
    ConversionOptions,
    ConversionResult,
    _baseline_prompt,
    _restore_sources,
    convert,
)

Text = tuple[float, float, str, float]


def _convert(
    tmp_path: Path, *pages: list[Text], edit: Callable[[Any], None] | None = None
) -> ConversionResult:
    document = pymupdf.open()
    for texts in pages:
        page = document.new_page(width=600, height=800)
        for x, y, text, size in texts:
            font = "cour" if text.startswith(("def ", "return ")) else "helv"
            page.insert_text((x, y), text, fontsize=size, fontname=font)
    if edit:
        edit(document)
    path = tmp_path / "input.pdf"
    document.save(path)
    document.close()
    return convert(path, ConversionOptions(mode="text"))


def _lines(*texts: str) -> list[Text]:
    return [(60, 150 + 24 * index, text, 11) for index, text in enumerate(texts)]


def _table(first: str, second: str, caption: str | None = None) -> list[Text]:
    rows = [("Key", "Value"), ("A", first), ("B", second)]
    texts: list[Text] = [
        (x, 150 + 20 * index, text, 11)
        for index, row in enumerate(rows)
        for x, text in zip((60, 210), row, strict=True)
    ]
    return texts + ([(60, 210, caption, 11)] if caption else [])


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (("1.5 mg", "2.5 mg"), "1.5 mg\n\n2.5 mg\n"),
        (("0.5 mg", "1.5 mg"), "0.5 mg\n\n1.5 mg\n"),
        (("0. zero", "1. one"), "0\\. zero\n\n1\\. one\n"),
        (("1.Alpha", "2.Beta"), "1. Alpha\n2. Beta\n"),
        (("1)10 mg", "2)20 mg"), "1. 10 mg\n2. 20 mg\n"),
    ],
)
def test_only_list_markers_open_a_numbered_list(
    tmp_path: Path, lines: tuple[str, ...], expected: str
) -> None:
    assert _convert(tmp_path, _lines(*lines)).source == expected


def test_footnote_of_a_numbered_item_is_kept(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        [
            (60, 150, "1. Alpha", 11),
            (102, 146, "1", 7),
            (60, 180, "2. Beta", 11),
            (60, 620, "1 First note", 9),
        ],
    )
    assert result.source == "1. Alpha ^[First note]\n2. Beta\n"


def test_footnote_of_a_row_with_separate_fragments_is_kept(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        [
            (60, 150, "Left part", 11),
            (300, 150, "Right part", 11),
            (352, 146, "1", 7),
            (60, 620, "1 First note", 9),
        ],
    )
    assert result.source == "Left part Right part ^[First note]\n"


def test_definition_without_an_emitted_reference_stays_visible(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        [
            (60, 60, "Title", 20),
            (108, 50, "1", 8),
            (60, 150, "Body one here", 11),
            (60, 620, "1 First note", 9),
            (60, 631, "goes on", 9),
        ],
    )
    assert result.source.endswith("Body one here\n\n1 First note goes on\n")


def test_adjacent_footnotes_stay_separate(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        [
            (60, 150, "Alpha", 11),
            (90, 146, "1", 7),
            (60, 185, "Beta", 11),
            (85, 181, "2", 7),
            (60, 620, "1 First note", 9),
            (60, 632, "2 Second note", 9),
        ],
    )
    assert result.source == "Alpha ^[First note]\n\nBeta ^[Second note]\n"


def test_numbered_headings_are_not_page_furniture(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        *(
            [
                (60, 60, f"Chapter {number}", 20),
                (60, 150, "First paragraph", 11),
                (60, 175, "Second paragraph", 11),
                (60, 780, f"Report 2024, page {number} of 2", 9),
            ]
            for number in (1, 2)
        ),
    )
    assert "= Chapter 1\n" in result.source
    assert "= Chapter 2\n" in result.source
    assert "Report" not in result.source


def test_margin_text_whose_number_does_not_count_pages_is_kept(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        *(
            [(60, 60, f"Table {number}", 11), (60, 150, "Text", 11), (60, 175, "More", 11)]
            for number in (2, 7)
        ),
    )
    assert "Table 2" in result.source
    assert "Table 7" in result.source


@pytest.mark.parametrize(
    "texts",
    [
        ("Total due: USD 120", "Total due: USD 121"),
        ("Total due: USD 120", "Total due: USD 120"),
        ("Total: USD (120.00)", "Total: USD (120.00)"),
        ("Total: 120.00 (USD)", "Total: 120.00 (USD)"),
        ("Total: 120", "Total: 121"),
        ("$ 120", "$ 121"),
        ("Invoice 1001", "Invoice 1002"),
        ("1 January 2026", "2 January 2026"),
        ("Question 1", "Question 2"),
        ("Step 1 of 3", "Step 2 of 3"),
        ("Growth: 5 %", "Growth: 6 %"),
        ("-3", "-2"),
    ],
)
@pytest.mark.parametrize("y", [60, 740])
def test_margin_values_that_grow_with_the_pages_are_kept(
    tmp_path: Path, texts: tuple[str, str], y: float
) -> None:
    body: Text = (60, 400, "Text", 11)
    pages = (sorted([body, (60, y, text, 11)], key=lambda item: item[1]) for text in texts)
    document = _convert(tmp_path, *pages).document
    paragraphs = [
        "".join(node.text for node in block.data["content"])
        for block in document.blocks
        if block.type == "paragraph"
    ]
    assert [text for text in paragraphs if text != "Text"] == list(texts)


def test_consecutive_values_apart_from_their_label_are_kept(tmp_path: Path) -> None:
    pages = (
        [(60, 60, "Invoice number", 11), (450, 60, str(number), 11), (60, 400, "Text", 11)]
        for number in (1001, 1002, 1003)
    )
    source = _convert(tmp_path, *pages).source
    assert all(str(number) in source for number in (1001, 1002, 1003))


@pytest.mark.parametrize(
    "footer",
    [
        "Page {n}",
        "Page {n} of 3",
        "{n} / 3",
        "{n}",
        "- {n} -",
        "Seite {n} von 3",
        "Report 2024 | p. {n}",
        "ACME {n}/3",
        "CAD User Guide | Page {n}",
        "Page {n} (CAD User Guide)",
        "Page {n} CAD User Guide",
    ],
)
def test_page_numbers_are_page_furniture(tmp_path: Path, footer: str) -> None:
    pages = ([(60, 400, "Text", 11), (60, 780, footer.format(n=n), 9)] for n in (1, 2, 3))
    assert _convert(tmp_path, *pages).source.replace("{.page-break}\n***\n\n", "") == (
        "Text\n\nText\n\nText\n"
    )


def test_running_head_with_a_page_number_at_the_line_end_is_page_furniture(tmp_path: Path) -> None:
    pages = (
        [(60, 40, "ACME report", 9), (530, 40, str(n), 9), (60, 400, "Text", 11)] for n in (1, 2, 3)
    )
    assert "ACME" not in _convert(tmp_path, *pages).source


def test_equal_text_at_different_heights_is_kept(tmp_path: Path) -> None:
    pages = ([(60, y, "Approved", 11), (60, 400, "Text", 11)] for y in (50, 80))
    assert _convert(tmp_path, *pages).source.count("Approved") == 2


def _grid(top: float, *rows: tuple[str, str], step: float = 18) -> list[Text]:
    return [
        (x, top + step * index, text, 11)
        for index, row in enumerate(rows)
        for x, text in zip((60, 210), row, strict=True)
    ]


def test_header_of_a_table_that_fills_the_page_is_kept(tmp_path: Path) -> None:
    pages = (
        _grid(80, ("Item", "Price"), *((f"{name}{n}", str(n)) for n in range(count)))
        for name, count in (("Fruit", 38), ("Veg", 38), ("Other", 5))
    )
    source = _convert(tmp_path, *pages).source
    assert source.startswith("|= Item |= Price |\n| Fruit0 | 0 |\n")
    assert source.count("Item") == 1


def test_table_header_with_numbers_in_the_top_margin_is_kept(tmp_path: Path) -> None:
    pages = (
        [
            (x, 80 + 18 * index, text, 11)
            for index, row in enumerate(
                [("Week", "1", "2"), *((f"{name}{n}", "5", "6") for n in range(4))]
            )
            for x, text in zip((60, 270, 440), row, strict=True)
        ]
        for name in ("Fruit", "Veg", "Other")
    )
    assert _convert(tmp_path, *pages).source.startswith("|= Week |= 1 |= 2 |\n| Fruit0 | 5 | 6 |\n")


def test_table_header_above_lowercase_rows_is_kept(tmp_path: Path) -> None:
    pages = (
        [
            (x, 94 + 14 * index, text, 11)
            for index, row in enumerate([("Item", "Status"), (a, "open"), (b, "Closed")])
            for x, text in zip((60, 210), row, strict=True)
        ]
        for a, b in (("grape", "Apple"), ("orange", "Fig"))
    )
    assert _convert(tmp_path, *pages).source.startswith("|= Item |= Status |\n| grape | open |\n")


@pytest.mark.parametrize("right", ["Page {n}", "Confidential"])
@pytest.mark.parametrize(
    ("head", "header", "first", "step"),
    [(75, 106, 18, 18), (82, 106, 18, 18), (75, 108, 26, 26), (80, 106, 14, 20), (40, 106, 18, 18)],
)
def test_running_head_above_an_aligned_table_is_page_furniture(
    tmp_path: Path, right: str, head: float, header: float, first: float, step: float
) -> None:
    pages = (
        _grid(head, ("ACME report", right.format(n=n)))
        + _grid(header, ("Item", "Price"))
        + _grid(header + first, *((f"{name}{row}", str(row)) for row in range(5)), step=step)
        for n, name in ((1, "Fruit"), (2, "Veg"))
    )
    source = _convert(tmp_path, *pages).source
    assert source.startswith("|= Item |= Price |\n")
    assert "ACME" not in source


@pytest.mark.parametrize("table_page", [0, 1, 2])
def test_running_head_above_prose_and_a_table_is_page_furniture(
    tmp_path: Path, table_page: int
) -> None:
    head = _grid(60, ("ACME report", "Confidential"))
    prose: list[Text] = [(60, 84, "A line of prose that runs across both columns of it", 11)]
    table = _grid(84, ("Item", "Price"), *((f"Fruit{row}", str(row)) for row in range(5)))
    pages = [head + (table if page == table_page else prose) for page in range(3)]
    assert "ACME" not in _convert(tmp_path, *pages).source


@pytest.mark.parametrize(
    "second",
    [
        [],
        [
            (60, 90, "Vegetables and other fresh goods", 11),
            *_grid(108, ("Leek", "1"), ("Kale", "2")),
        ],
    ],
)
def test_table_header_above_no_row_on_one_page_is_kept(tmp_path: Path, second: list[Text]) -> None:
    header = _grid(72, ("Item", "Price"))
    first = _grid(90, *((f"Fruit{row}", str(row)) for row in range(5)))
    source = _convert(tmp_path, header + first, header + second).source
    assert source.startswith("|= Item |= Price |\n| Fruit0 | 0 |\n")


@pytest.mark.parametrize("step", [18, 28, 40])
@pytest.mark.parametrize("last", [1, 5])
def test_table_header_is_kept_at_any_row_spacing(tmp_path: Path, step: float, last: int) -> None:
    pages = (
        _grid(72, ("Item", "Price"), *((f"{name}{n}", str(n)) for n in range(count)), step=step)
        for name, count in (("Fruit", 5), ("Veg", last))
    )
    source = _convert(tmp_path, *pages).source
    assert source.startswith("|= Item |= Price |\n| Fruit0 | 0 |\n")
    assert "Veg0" in source


def test_table_header_set_off_from_its_rows_is_kept(tmp_path: Path) -> None:
    pages = (
        _grid(72, ("Item", "Price")) + _grid(98, *((f"{name}{n}", str(n)) for n in range(5)))
        for name in ("Fruit", "Veg")
    )
    assert _convert(tmp_path, *pages).source.startswith("|= Item |= Price |\n| Fruit0 | 0 |\n")


def test_letterhead_in_columns_is_page_furniture(tmp_path: Path) -> None:
    pages = (
        [
            *_grid(30, ("ACME Ltd", "Phone 555"), ("1 Main St", "Fax 556"), ("Town", f"Page {n}")),
            (60, 300, "Text", 11),
        ]
        for n in (1, 2)
    )
    assert _convert(tmp_path, *pages).source == "Text\n\n{.page-break}\n***\n\nText\n"


def test_table_header_in_the_top_margin_is_kept(tmp_path: Path) -> None:
    pages = (
        [
            (x, 72 + 18 * index, text, 11)
            for index, row in enumerate([("Item", "Price"), (a, "1"), (b, "2"), (c, "3")])
            for x, text in zip((60, 210), row, strict=True)
        ]
        for a, b, c in (("Apple", "Pear", "Plum"), ("Fig", "Lime", "Kiwi"))
    )
    source = _convert(tmp_path, *pages).source
    assert source.startswith("|= Item |= Price |\n| Apple | 1 |\n")
    assert source.count("Item") == 1


def test_tables_with_different_captions_stay_separate(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        _table("1", "2", "Table 1: Apples"),
        _table("3", "4", "Table 2: Pears"),
    )
    assert "^ Table 1: Apples\n\n{.page-break}\n***\n" in result.source
    assert result.source.endswith("| B | 4 |\n^ Table 2: Pears\n")


@pytest.mark.parametrize(
    ("caption", "marker"),
    [
        ("Table 1: Apples", " (continued)"),
        ("Table 1: Apples (kg)", " (continued)"),
        ("Table 1: Apples", " - continued"),
    ],
)
def test_table_with_a_continued_caption_is_merged(
    tmp_path: Path, caption: str, marker: str
) -> None:
    result = _convert(
        tmp_path,
        _table("1", "2", caption),
        _table("3", "4", f"{caption}{marker}"),
    )
    assert result.source.endswith(f"| B | 2 |\n| A | 3 |\n| B | 4 |\n^ {caption}\n")


@pytest.mark.parametrize("dash", ["-", "\N{EN DASH}", "\N{EM DASH}"])
def test_a_dash_before_continued_is_no_part_of_the_caption(dash: str) -> None:
    caption = {"caption": [{"type": "text", "text": f"Table 1: Apples {dash} continued"}]}
    plain = {"caption": [{"type": "text", "text": "Table 1: Apples"}]}
    assert _caption_key(caption) == _caption_key(plain)


def test_large_page_count_is_page_furniture(tmp_path: Path) -> None:
    pages = ([(60, 150, "Text", 11), (60, 780, f"Page {n} of 2", 16)] for n in (1, 2))
    assert "Page" not in _convert(tmp_path, *pages).source


def test_provider_prompt_names_no_local_folder() -> None:
    figure = {"type": "figure", "src": "../client-name/images/page-1-raster-1.png", "alt": ""}
    prompt = _baseline_prompt({"version": 1, "blocks": [figure]})
    assert "images/page-1-raster-1.png" in prompt
    assert "client-name" not in prompt
    answer = {"version": 1, "blocks": [{**figure, "src": "images/page-1-raster-1.png"}, None]}
    restored = _restore_sources({"version": 1, "blocks": [figure]}, answer)
    assert restored["blocks"] == [figure, None]


def test_asset_on_another_drive_gets_an_absolute_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def another_drive(*_paths: Path) -> str:
        raise ValueError("path is on mount 'D:'")

    monkeypatch.setattr(os.path, "relpath", another_drive)
    target = tmp_path / "assets" / "a.png"
    assert _asset_source(target, tmp_path) == target.resolve().as_uri()


def test_provenance_keeps_its_page_after_a_table_merge(tmp_path: Path) -> None:
    code: list[Text] = [(60, 300, "def hello():", 11), (60, 315, "return 42", 11)]
    result = _convert(tmp_path, _table("1", "2"), _table("3", "4") + code)
    assert [block.type for block in result.document.blocks] == ["table", "code_block"]
    assert [(entry.block, entry.page) for entry in result.document.provenance] == [(1, 2)]


def _link_to_second_page(document: Any) -> None:
    document[0].insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": pymupdf.Rect(60, 138, 130, 154),
            "page": 1,
            "to": pymupdf.Point(60, 150),
        }
    )


def _direct_link_to_second_page(document: Any) -> None:
    _link_to_second_page(document)
    link = document[0].get_links()[0]["xref"]
    document.xref_set_key(link, "A", "null")
    document.xref_set_key(link, "Dest", f"[{document[1].xref} 0 R /XYZ 60 650 0]")


def test_link_with_a_direct_destination_is_kept(tmp_path: Path) -> None:
    result = _convert(
        tmp_path, _lines("See page two"), _lines("Target"), edit=_direct_link_to_second_page
    )
    assert result.source.startswith("[See page two](#page-2)\n")
    assert result.source.endswith("{#page-2}\nTarget\n")


def test_link_to_a_page_without_an_anchor_becomes_text(tmp_path: Path) -> None:
    result = _convert(
        tmp_path,
        _lines("See page two"),
        _lines("1. Alpha", "2. Beta"),
        edit=_link_to_second_page,
    )
    assert result.source.startswith("See page two\n")
    assert result.warnings == (
        "dropped 1 internal link run(s) whose destination page has no "
        "heading, paragraph or figure to anchor",
    )


def _images(tmp_path: Path) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    for index, size in enumerate(((10, 20), (20, 10))):
        image = tmp_path / f"{index}.png"
        Image.new("RGB", size, (255, 0, 0)).save(image)
        top = 100 + 100 * index
        page.insert_image(pymupdf.Rect(60, top, 60 + size[0], top + size[1]), filename=image)
    path = tmp_path / "images.pdf"
    document.save(path)
    document.close()
    return path


@pytest.mark.parametrize(
    ("assets", "output", "prefix"),
    [
        ("media/assets", "report.crv", "media/assets"),
        ("out/media", "out/report.crv", "media"),
        ("media", "out/report.crv", "../media"),
        ("media/assets", None, "media/assets"),
    ],
)
def test_asset_references_resolve_from_the_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    assets: str,
    output: str | None,
    prefix: str,
) -> None:
    pdf = _images(tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    arguments = [str(pdf), "--mode", "text", "--assets-dir", assets]
    assert main([*arguments, "-o", output] if output else arguments) == 0
    source = Path(output).read_text(encoding="utf-8") if output else capsys.readouterr().out
    # Same bytes, different shape: two files.
    assert source == f"![]({prefix}/page-1-raster-1.png)\n\n![]({prefix}/page-1-raster-2.png)\n"
