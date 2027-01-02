"""Text, notes, tables and references a PDF states must reach the Carve output."""

import os
from collections.abc import Callable, Sequence
from operator import itemgetter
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


def _grid(
    top: float, *rows: tuple[str, ...], step: float = 18, x: Sequence[float] = (60, 210)
) -> list[Text]:
    return [
        (left, top + step * index, text, 11)
        for index, row in enumerate(rows)
        for left, text in zip(x, row, strict=True)
    ]


@pytest.mark.parametrize("y", [60, 780])
@pytest.mark.parametrize(
    ("line", "numbers", "kept"),
    [
        ("Total due: USD {n}", (120, 121), True),
        ("Total due: USD {n}", (120, 120), True),
        ("$ {n}", (120, 121), True),
        ("Total: USD ({n}.00)", (120, 120), True),
        ("Total: {n}.00 (USD)", (120, 120), True),
        ("Total: {n}.00 ( USD )", (120, 120), True),
        ("Total: {n}.00 (USD, net)", (120, 120), True),
        ("Total: {n}.00 (USD incl. tax)", (120, 120), True),
        ("Price per page: {n} USD", (5, 5), True),
        ("Price per page: {n} USD", (5, 6), True),
        ("Price per page {n} USD net", (5, 6), True),
        ("Pages: {n} USD", (5, 6), True),
        ("Pages: {n} USD net", (5, 6), True),
        ("Print rates | Page: {n} USD net", (5, 6), True),
        ("Price per page: {n} CAD net", (5, 6), True),
        ("Pages: {n} CAD net", (5, 6), True),
        ("Print rates | Page: {n} (CAD, net)", (5, 6), True),
        ("Page {n} (CAD) incl. tax", (5, 6), True),
        ("Page {n} / 50 CAD net", (1, 2), True),
        ("Page {n} CAD", (5, 6), True),
        ("{n} CAD net", (5, 6), True),
        ("Page {n} EUR", (5, 6), True),
        ("Page {n} USD 5", (1, 2), True),
        ("Total: {n}", (120, 121), True),
        ("Invoice {n}", (1001, 1002), True),
        ("{n} January 2026", (1, 2), True),
        ("Question {n}", (1, 2), True),
        ("Step {n} of 3", (1, 2), True),
        ("Growth: {n} %", (5, 6), True),
        ("{n}", (-3, -2), True),
        ("Page {n}", (1, 2), False),
        ("Page {n}", (11, 12), False),
        ("Page {n} of 2", (1, 2), False),
        ("{n} / 2", (1, 2), False),
        ("{n}", (1, 2), False),
        ("- {n} -", (1, 2), False),
        ("Seite {n} von 2", (1, 2), False),
        ("Report 2024 | p. {n}", (1, 2), False),
        ("ACME {n}/2", (1, 2), False),
        ("CAD User Guide | Page {n}", (1, 2), False),
        ("Page {n} (CAD User Guide)", (1, 2), False),
        ("Page: {n} ( CAD User Guide )", (1, 2), False),
        ("Page No. {n} CAD User Guide", (1, 2), False),
        ("Page {n} of 2 ( CAD User Guide )", (1, 2), False),
        ("{n} / 2 CAD User Guide", (1, 2), False),
        ("Page {n} ( CAD/CAM User Guide )", (1, 2), False),
        ("Page {n} CAD User Guide", (11, 12), False),
        ("ACME | Page {n} (CAD User Guide)", (1, 2), False),
        ("Confidential", (1, 2), False),
        # Known limits: these amounts look like a page number before a title, or like a footer.
        ("Page {n} CAD net", (5, 6), False),
        ("Total: {n}", (120, 120), False),
    ],
)
def test_margin_line_is_kept_unless_it_repeats_or_counts_pages(
    tmp_path: Path, y: float, line: str, numbers: tuple[int, int], kept: bool
) -> None:
    lines = [line.format(n=number) for number in numbers]
    # The drawing order decides whether a line joins the paragraph before it.
    pages = (
        sorted([(60, 400, "Text", 11), (60, y, text, 11)], key=itemgetter(1)) for text in lines
    )
    paragraphs = [
        "".join(node.text for node in block.data["content"])
        for block in _convert(tmp_path, *pages).document.blocks
        if block.type == "paragraph"
    ]
    assert [text for text in paragraphs if text != "Text"] == (lines if kept else [])


@pytest.mark.parametrize(
    ("left", "numbers", "kept"),
    [("Invoice number", (1001, 1002, 1003), True), ("ACME report", (1, 2, 3), False)],
)
def test_number_at_the_end_of_a_margin_line(
    tmp_path: Path, left: str, numbers: tuple[int, ...], kept: bool
) -> None:
    pages = (
        [(60, 40, left, 9), (530, 40, str(number), 9), (60, 400, "Text", 11)] for number in numbers
    )
    assert (left in _convert(tmp_path, *pages).source) is kept


@pytest.mark.parametrize(("pages", "kept"), [(2, True), (3, False)])
def test_page_number_before_a_distant_cad_title(tmp_path: Path, pages: int, kept: bool) -> None:
    rows = (
        [(60, 40, str(n), 9), (450, 40, "CAD User Guide", 9), (60, 400, "Text", 11)]
        for n in range(1, pages + 1)
    )
    assert ("CAD" in _convert(tmp_path, *rows).source) is kept


_HEADER = ("Item", "Price")


def _body(name: str, top: float, *, count: int = 5, step: float = 18) -> list[Text]:
    return _grid(top, *((f"{name}{row}", str(row)) for row in range(count)), step=step)


def _headed(head: float, header: float, first: float, step: float, right: str) -> list[list[Text]]:
    return [
        _grid(head, ("ACME report", right.format(n=n)))
        + _grid(header, _HEADER)
        + _body(name, first, step=step)
        for n, name in ((1, "Fruit"), (2, "Veg"))
    ]


@pytest.mark.parametrize("right", ["Page {n}", "Confidential"])
@pytest.mark.parametrize(
    ("head", "header", "first", "step"),
    [
        (75, 106, 124, 18),
        (82, 106, 124, 18),
        (75, 108, 134, 26),
        (80, 106, 120, 20),
        (72, 106, 136, 18),
        (40, 106, 124, 18),
    ],
)
def test_running_head_does_not_become_the_header_of_a_table(
    tmp_path: Path, head: float, header: float, first: float, step: float, right: str
) -> None:
    source = _convert(tmp_path, *_headed(head, header, first, step, right)).source
    assert source.startswith("|= Item |= Price |\n| Fruit0 | 0 |\n")
    assert "ACME" not in source


def test_letterhead_in_columns_does_not_become_a_table(tmp_path: Path) -> None:
    pages = (
        [
            *_grid(30, ("ACME Ltd", "Phone 555"), (town, fax), ("Town", f"Page {n}")),
            (60, 300, "Text", 11),
        ]
        for n, town, fax in ((1, "North", "Fax 556"), (2, "South", "Fax 557"))
    )
    source = _convert(tmp_path, *pages).source
    assert "|" not in source
    assert "ACME" not in source


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param([_grid(80, _HEADER) + _body(n, 108, step=28) for n in "AB"], id="wide rows"),
        pytest.param([_grid(72, _HEADER) + _body(n, 98) for n in "AB"], id="header set off"),
        pytest.param([_grid(80, _HEADER) + _body(n, 98, count=38) for n in "AB"], id="full page"),
        pytest.param(
            [_grid(72, _HEADER) + _body("A", 90), [*_grid(72, _HEADER), (60, 110, "Notes", 11)]],
            id="section label",
        ),
        pytest.param(
            [
                [
                    *_grid(72, _HEADER),
                    (60, 90, "A description up to here", 11),
                    (229, 90, "5", 11),
                    *_body(n, 108),
                ]
                for n in "AB"
            ],
            id="right-aligned cells",
        ),
    ],
)
def test_repeated_table_header_in_the_top_margin_is_left_out(
    tmp_path: Path, pages: list[list[Text]]
) -> None:
    """A known limit: nothing certain tells such a header from a running head."""
    assert "Price" not in _convert(tmp_path, *pages).source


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
