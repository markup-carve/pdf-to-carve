"""Permissively licensed PDFium backend for extraction and rendering."""

from __future__ import annotations

import ctypes
import hashlib
import itertools
import json
import math
import os
import re
import statistics
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple

import pypdfium2 as pdfium

from .model import DocumentError, _validate_table_grid

# A gap wider than this share of the size on the page can be a word space.
WORD_GAP = 0.25
# The limit for a certain space, `_sure_space`, is at most this many times as wide.
WIDE = 2


def _page_links(page: pdfium.PdfPage) -> list[dict[str, Any]]:
    """Return external URI annotations in top-left page coordinates."""
    height = page.get_height()
    result = []
    count = pdfium.raw.FPDFPage_GetAnnotCount(page.raw)
    for index in range(count):
        annotation = pdfium.raw.FPDFPage_GetAnnot(page.raw, index)
        if not annotation:
            continue
        try:
            if pdfium.raw.FPDFAnnot_GetSubtype(annotation) != pdfium.raw.FPDF_ANNOT_LINK:
                continue
            link = pdfium.raw.FPDFAnnot_GetLink(annotation)
            action = pdfium.raw.FPDFLink_GetAction(link) if link else None
            action_type = pdfium.raw.FPDFAction_GetType(action) if action else 0
            destination = pdfium.raw.FPDFLink_GetDest(page.pdf.raw, link) if link else None
            url = None
            if action and action_type == pdfium.raw.PDFACTION_URI:
                length = pdfium.raw.FPDFAction_GetURIPath(page.pdf.raw, action, None, 0)
                if length <= 1 or length > 65_536:
                    continue
                buffer = ctypes.create_string_buffer(length)
                if not pdfium.raw.FPDFAction_GetURIPath(page.pdf.raw, action, buffer, length):
                    continue
                url = buffer.value.decode("utf-8", errors="replace")
            elif destination or (action and action_type == pdfium.raw.PDFACTION_GOTO):
                if not destination:
                    destination = pdfium.raw.FPDFAction_GetDest(page.pdf.raw, action)
                target = pdfium.raw.FPDFDest_GetDestPageIndex(page.pdf.raw, destination)
                if target >= 0:
                    url = f"#page-{target + 1}"
            if url is None:
                continue
            rectangle = pdfium.raw.FS_RECTF()
            if not pdfium.raw.FPDFAnnot_GetRect(annotation, ctypes.byref(rectangle)):
                continue
            result.append(
                {
                    "bbox": [
                        float(rectangle.left),
                        height - float(rectangle.top),
                        float(rectangle.right),
                        height - float(rectangle.bottom),
                    ],
                    "url": url,
                }
            )
        finally:
            pdfium.raw.FPDFPage_CloseAnnot(annotation)
    return result


def _page_bounds(item: Any) -> list[float]:
    """Return the bounds of an object as the page shows them; the vertical axis points up.

    The bounds of PDFium leave out where the page puts a form that holds the object.
    """
    left, bottom, right, top = item.get_bounds()
    corners = [(left, bottom), (left, top), (right, bottom), (right, top)]
    form = item.container
    while form is not None:
        outer = form.get_matrix()
        corners = [outer.on_point(x, y) for x, y in corners]
        form = form.container
    xs, ys = zip(*corners, strict=True)
    return [min(xs), min(ys), max(xs), max(ys)]


def _from_top(bounds: list[float], page_height: float) -> list[float]:
    """Turn bounds with an upward axis into top-left page coordinates."""
    left, bottom, right, top = bounds
    return [left, page_height - top, right, page_height - bottom]


def _page_paths(page: pdfium.PdfPage) -> list[list[float]]:
    """Return path bounds in top-left page coordinates for decoration matching."""
    height = page.get_height()
    return [
        _from_top(_page_bounds(item), height)
        for item in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_PATH,), max_depth=8)
    ]


def _horizontal_coverage(first: list[float], second: list[float]) -> float:
    overlap = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    return overlap / max(0.01, first[2] - first[0])


def _vertical_coverage(first: list[float], second: list[float]) -> float:
    overlap = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    return overlap / max(0.01, first[3] - first[1])


def _decorate_fragment(
    fragment: dict[str, Any], links: list[dict[str, Any]], paths: list[list[float]]
) -> None:
    bbox = fragment["bbox"]
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    for link in links:
        if (
            _horizontal_coverage(bbox, link["bbox"]) >= 0.7
            and _vertical_coverage(bbox, link["bbox"]) >= 0.5
        ):
            fragment["url"] = link["url"]
            break
    for path in paths:
        path_width = path[2] - path[0]
        path_height = path[3] - path[1]
        if path_width > width + fragment["size"] * 1.5:
            continue
        horizontal = _horizontal_coverage(bbox, path)
        if horizontal < 0.7:
            continue
        if (
            path_height <= max(1.5, fragment["size"] * 0.2)
            and bbox[3] - fragment["size"] * 0.15 <= path[1] <= bbox[3] + fragment["size"] * 0.45
        ):
            fragment["underline"] = True
        elif height * 0.65 <= path_height <= height * 1.8 and _vertical_coverage(bbox, path) >= 0.6:
            fragment["highlight"] = True


def _range(document: pdfium.PdfDocument, start: int, end: int | None) -> range:
    last = len(document) if end is None else min(end, len(document))
    if start < 1 or start > last:
        raise ValueError(f"invalid page range {start}-{last} for {len(document)} pages")
    return range(start - 1, last)


def _drop_out_of_range_internal_links(objects: list[list[dict[str, Any]]], pages: list[int]) -> int:
    """Remove links whose generated page anchor cannot exist in the selected range."""
    selected = {number + 1 for number in pages}
    dropped = 0
    for page in objects:
        for item in page:
            for run in item["runs"]:
                match = re.fullmatch(r"#page-(\d+)", run.get("url", ""))
                if match and int(match.group(1)) not in selected:
                    run.pop("url")
                    dropped += 1
    return dropped


def _object_key(item: Any) -> int | None:
    return ctypes.cast(item, ctypes.c_void_p).value


def _indentations(text_page: pdfium.PdfTextPage) -> dict[int | None, int]:
    """Count the columns before the first visible glyph of each text object.

    Gap and advance are distances on the page, so scale and rotation of the text
    apply to both alike. The advance is the lower median of the glyph pairs, which
    includes character spacing and skips collapsed spaces inside the line. With
    fewer than three pairs it has to be close to the width of the first glyph,
    because one pair moved together would decide alone.
    """
    first: dict[int | None, tuple[float, float]] = {}
    gaps: dict[int | None, float] = {}
    widths: dict[int | None, float] = {}
    advances: dict[int | None, list[float]] = {}
    x, y = ctypes.c_double(), ctypes.c_double()
    box = pdfium.raw.FS_RECTF()
    previous: tuple[int | None, tuple[float, float]] = (None, (0.0, 0.0))
    for index in range(text_page.count_chars()):
        key = _object_key(pdfium.raw.FPDFText_GetTextObject(text_page.raw, index))
        if key is None:
            continue
        pdfium.raw.FPDFText_GetCharOrigin(text_page.raw, index, x, y)
        origin = (x.value, y.value)
        start = first.setdefault(key, origin)
        if key in gaps:
            if previous[0] == key:
                distance = math.dist(previous[1], origin)
                if distance > 0.01:  # A space that PDFium adds has no width.
                    advances[key].append(distance)
        elif not chr(pdfium.raw.FPDFText_GetUnicode(text_page.raw, index)).isspace():
            gaps[key] = math.dist(start, origin)
            advances[key] = []
            pdfium.raw.FPDFText_GetLooseCharBox(text_page.raw, index, box)
            upright = abs(origin[0] - start[0]) >= abs(origin[1] - start[1])
            widths[key] = box.right - box.left if upright else box.top - box.bottom
        previous = (key, origin)
    columns = {}
    for key, gap in gaps.items():
        advance = statistics.median_low(advances[key] or [0.0])
        width = abs(widths[key])
        if len(advances[key]) < 3 and not width * 0.9 <= advance <= width * 1.5:
            advance = width
        if advance > 0:
            columns[key] = round(gap / advance)
    return columns


def _restore_hyphens(fragments: list[dict[str, Any]], text_page: pdfium.PdfTextPage) -> None:
    """Put back the hyphen of a word that a line break splits; PDFium reports a control code."""
    split = [fragment for fragment in fragments if fragment["text"].rstrip().endswith("\x02")]
    if not split:
        return
    hyphens = {
        _object_key(pdfium.raw.FPDFText_GetTextObject(text_page.raw, index))
        for index in range(text_page.count_chars())
        if pdfium.raw.FPDFText_IsHyphen(text_page.raw, index) == 1
    }
    for fragment in split:
        if fragment["object"] in hyphens:
            fragment["text"] = fragment["text"].rstrip()[:-1] + "-"


def _mark_spaces(fragments: list[dict[str, Any]], text_page: pdfium.PdfTextPage) -> None:
    """Note whether PDFium sees a word space before a text object.

    A browser shrinks its pages, so a gap can be wide for the size on the page and narrow for the
    font size: a space, or the margins of two letters, which are broad around a quote or a bracket
    in code. Only a page with such a gap is read. Between two single
    letters or digits a narrow gap needs a space in the PDF, since PDFium also adds one for
    letter spacing.
    """
    pairs = {}
    for before, after in itertools.pairwise(fragments):
        gap = after["bbox"][0] - before["bbox"][2]
        least = max(before["points"], after["points"]) * WORD_GAP
        if least < gap <= _sure_space(before, after):
            narrow = gap <= min(least * 4 / 3, max(before["wide"], after["wide"]) * WORD_GAP)
            pairs[before["object"], after["object"]] = before, after, narrow
    if not pairs:
        return
    previous, spaced, drawn = None, False, False
    for index in range(text_page.count_chars()):
        if chr(pdfium.raw.FPDFText_GetUnicode(text_page.raw, index)).isspace():
            spaced = True
            drawn = drawn or pdfium.raw.FPDFText_IsGenerated(text_page.raw, index) == 0
            continue
        key = _object_key(pdfium.raw.FPDFText_GetTextObject(text_page.raw, index))
        if key is None:
            continue
        if spaced and (previous, key) in pairs:
            before, after, narrow = pairs[previous, key]
            ends = before["text"].strip(), after["text"].strip()
            single = any(
                all(len(text) == 1 and kind(text) for text in ends)
                for kind in (str.isalpha, str.isdigit)
            )
            after["spaced"] = drawn or not (single and narrow)
        previous, spaced, drawn = key, False, False


def _glyph_width(text_page: pdfium.PdfTextPage, index: int, box: Any, *, upright: bool) -> float:
    pdfium.raw.FPDFText_GetLooseCharBox(text_page.raw, index, box)
    return abs(box.right - box.left if upright else box.top - box.bottom)


class _Spacing:
    """The distances between the words of one text object."""

    def __init__(self) -> None:
        self.words = 0
        self.advances: list[float] = []
        self.gaps: list[tuple[int, float]] = []  # the number of a word and the gap before it

    def wide(self, em: float) -> list[int]:
        """Return the words that follow a column gap, counted from the end of the text."""
        # The usual advance covers spaced letters.
        least = max(em * 1.5, statistics.median_low(self.advances or [0.0]) * 2)
        return [self.words - word + 1 for word, gap in self.gaps if gap >= least]


def _spacings(text_page: pdfium.PdfTextPage, wanted: set[int | None]) -> dict[int | None, _Spacing]:
    """Measure the distances between the visible glyphs of the wanted text objects."""
    result: dict[int | None, _Spacing] = {}
    x, y = ctypes.c_double(), ctypes.c_double()
    box = pdfium.raw.FS_RECTF()
    previous: tuple[int | None, int, tuple[float, float]] = (None, 0, (0.0, 0.0))
    spaced = False
    for index in range(text_page.count_chars()):
        key = _object_key(pdfium.raw.FPDFText_GetTextObject(text_page.raw, index))
        if key is not None and key not in wanted:
            continue
        # A space that PDFium adds can belong to no object.
        space = chr(pdfium.raw.FPDFText_GetUnicode(text_page.raw, index)).isspace()
        pdfium.raw.FPDFText_GetCharOrigin(text_page.raw, index, x, y)
        origin = (x.value, y.value)
        if space:
            drawn = pdfium.raw.FPDFText_IsGenerated(text_page.raw, index) == 0
            if drawn and not spaced and key is not None and previous[0] == key:
                result[key].advances.append(math.dist(previous[2], origin))
            spaced = True
            continue
        if key is None:
            continue
        spacing = result.setdefault(key, _Spacing())
        if previous[0] != key:
            spacing.words += 1
        elif spaced:
            spacing.words += 1
            before = previous[2]
            upright = abs(origin[0] - before[0]) >= abs(origin[1] - before[1])
            width = _glyph_width(text_page, previous[1], box, upright=upright)
            spacing.gaps.append((spacing.words, math.dist(before, origin) - width))
        else:
            spacing.advances.append(math.dist(previous[2], origin))
        previous = (key, index, origin)
        spaced = False
    return result


def _mark_gaps(fragments: list[dict[str, Any]], text_page: pdfium.PdfTextPage) -> None:
    """Note the column gaps inside a text object, which can hold several columns.

    Only a chart asks for them, and only beside a number, so other texts are not read.
    """
    numbered = {
        fragment["object"]: fragment
        for fragment in fragments
        if len(words := fragment["text"].split()) > 1
        and any(any(map(str.isnumeric, word)) and not any(map(str.isalpha, word)) for word in words)
    }
    if not numbered:
        return
    places = _Places([{"runs": [fragment]} for fragment in fragments])
    for key, spacing in _spacings(text_page, set(numbered)).items():
        fragment = numbered[key]
        gaps = spacing.wide(fragment["em"])
        if gaps and spacing.words == len(fragment["text"].split()):
            clear = _stands_alone(fragment, places)
            fragment["gaps"] = [(gap, clear) for gap in gaps]


def _stands_alone(fragment: dict[str, Any], places: _Places) -> bool:
    """Whether no other text is drawn over the text object or a word space beside it."""
    left, bottom, right, top = fragment["place"]
    near = fragment["em"] * 0.75
    return not any(
        item["runs"][0] is not fragment
        and place[2] > left - near
        and place[0] < right + near
        and _beside(place, fragment["place"])
        for item, place in places.between(bottom, top)
    )


def _indent(fragments: list[dict[str, Any]], text_page: pdfium.PdfTextPage) -> None:
    """Restore the run of leading spaces that PDFium reports as one."""
    keys = [fragment.pop("object") for fragment in fragments]
    indented = [
        (fragment, key)
        for fragment, key in zip(fragments, keys, strict=True)
        if fragment["monospace"] and fragment["text"][:1].isspace()
    ]
    if not indented:
        return
    columns = _indentations(text_page)
    for fragment, key in indented:
        text = fragment["text"]
        leading = text[: len(text) - len(text.lstrip())]
        fragment["indent"] = leading if "\t" in leading else " " * columns.get(key, len(leading))


def _font_size(item: Any) -> tuple[float, float]:
    """Return the height and the larger side of the font of a text object on the page.

    The font size of PDFium leaves out the text matrix and the forms around the text.
    """
    matrix = item.get_matrix()
    form = item.container
    while form is not None:
        matrix = matrix.multiply(form.get_matrix())
        form = form.container
    a, b, c, d, _, _ = matrix.get()
    size = abs(item.get_font_size())
    width, side = math.hypot(a, b), math.hypot(c, d)
    # A slant makes the side longer, but not the text higher.
    height = abs(a * d - b * c) / width if width else side
    return size * height, size * max(width, side)


def _fragments(page: pdfium.PdfPage, *, gaps: bool = False) -> list[dict[str, Any]]:
    """Return the text objects of a page in drawing order.

    With `gaps`, they also note the column gaps inside one text object.
    """
    height = page.get_height()
    text_page = page.get_textpage()
    try:
        fragments = []
        for item in page.get_objects(
            filter=(pdfium.raw.FPDF_PAGEOBJ_TEXT,), max_depth=8, textpage=text_page
        ):
            text = item.extract().replace("\r", " ").replace("\n", " ")
            # Python takes these control characters for spaces and would drop them.
            text = re.sub(r"[\x0b\x0c\x1c-\x1f]", "\N{REPLACEMENT CHARACTER}", text)
            if not text.strip():
                continue
            (points, em), place = _font_size(item), _page_bounds(item)
            shown = place if all(map(math.isfinite, place)) else list(item.get_bounds())
            font = item.get_font()
            base_font = font.get_base_name().lower()
            family = font.get_family_name().lower()
            fragments.append(
                {
                    "text": text,
                    "size": float(item.get_font_size()),
                    "points": points,
                    "wide": _widest_size(abs(item.get_font_size()), points),
                    "em": em,
                    "bbox": _from_top(shown, height),
                    "place": place,
                    "bold": any(name in base_font for name in ("bold", "heavy", "black")),
                    "italic": any(name in base_font for name in ("italic", "oblique", "slanted")),
                    "monospace": any(
                        name in base_font or name in family for name in ("mono", "courier")
                    ),
                    "object": _object_key(item.raw),
                }
            )
        _restore_hyphens(fragments, text_page)
        _mark_spaces(fragments, text_page)
        if gaps:
            _mark_gaps(fragments, text_page)
        _indent(fragments, text_page)
        return fragments
    finally:
        text_page.close()


def _sure_space(before: dict[str, Any], after: dict[str, Any]) -> float:
    """Return the gap from which two text objects are apart whatever PDFium says."""
    if before["monospace"] and after["monospace"]:
        # Letters fill a cell of 0.6 em, so even two margins are narrower than a space.
        return max(before["points"], after["points"]) * WORD_GAP * WIDE
    return max(before["wide"], after["wide"]) * WORD_GAP


def _widest_size(size: float, points: float) -> float:
    if not (math.isfinite(points) and points > 0):
        return size
    return min(max(size, points), points * WIDE)


def _use_one_size_unit(fragments: list[dict[str, Any]]) -> None:
    """Make the font sizes of a document comparable.

    `points` is the size on the page. `size` keeps the scale of a browser, which prints at
    0.75: it sets lines further apart than a text processor, and the rules for lists and
    paragraphs fit its unscaled sizes.
    """
    known = [item for item in fragments if math.isfinite(item["points"]) and item["points"] > 0]
    scales = [abs(item["size"]) / item["points"] for item in known]
    unit = min(max(1.0, statistics.median_low(scales or [1.0])), 4 / 3)
    for item in fragments:
        item["size"] = abs(item["size"])
        if not (math.isfinite(item["points"]) and item["points"] > 0):
            item["points"] = item["size"]
        # The matrices are single precision; equal sizes have to stay equal.
        elif not math.isclose(item["points"] * unit, item["size"], rel_tol=1e-3):
            item["size"] = item["points"] * unit


def _document_objects(
    document: pdfium.PdfDocument, pages: list[int], *, gaps: bool = False
) -> list[list[dict[str, Any]]]:
    fragments = [_fragments(document[number], gaps=gaps) for number in pages]
    _use_one_size_unit([item for page in fragments for item in page])
    return [_objects(document[number], page) for number, page in zip(pages, fragments, strict=True)]


def _objects(
    page: pdfium.PdfPage, fragments: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Return text objects in visual column-major order and top-left coordinates."""
    if fragments is None:
        fragments = _fragments(page)
    links = _page_links(page)
    paths = _page_paths(page)
    for fragment in fragments:
        _decorate_fragment(fragment, links, paths)
    rows: list[dict[str, Any]] = []
    for item in fragments:
        if not rows:
            item["runs"] = [dict(item)]
            rows.append(item)
            continue
        previous = rows[-1]
        old = previous["bbox"]
        new = item["bbox"]
        em = max(previous["size"], item["size"])
        points = max(previous["points"], item["points"])
        same_line = abs((old[1] + old[3]) / 2 - (new[1] + new[3]) / 2) <= em * 0.45
        forward = new[0] >= old[0] and new[0] - old[2] < em * 1.5
        if not same_line or not forward:
            item["text"] = item["text"].strip()
            item["runs"] = [dict(item)]
            rows.append(item)
            continue
        gap = max(0.0, new[0] - old[2])
        sure = _sure_space(previous | {"monospace": previous["runs"][-1]["monospace"]}, item)
        separator = ""
        if (
            not previous["text"].endswith((" ", "\t"))
            and not item["text"].startswith((" ", "\t"))
            and gap > (points * WORD_GAP if item.get("spaced") else sure)
        ):
            separator = " "
        if (
            not separator
            and previous["text"].endswith((".", "?", "!", ":", ";"))
            and item["text"][:1].isupper()
        ):
            separator = " "
        if item["text"][:1] in ",.;:!?)]}" and previous["text"].endswith((" ", "\t")):
            previous["text"] = previous["text"].rstrip()
            previous["runs"][-1]["text"] = previous["runs"][-1]["text"].rstrip()
        previous["text"] = previous["text"] + separator + item["text"]
        run = dict(item)
        run["text"] = separator + run["text"]
        previous["runs"].append(run)
        previous["size"] = em
        previous["points"] = points
        previous["wide"] = max(previous["wide"], item["wide"])
        previous["bbox"] = [
            min(old[0], new[0]),
            min(old[1], new[1]),
            max(old[2], new[2]),
            max(old[3], new[3]),
        ]
    for row in rows:
        row["text"] = row["text"].strip()
        if row["runs"]:
            row["runs"][0]["text"] = row["runs"][0]["text"].lstrip()
            row["runs"][-1]["text"] = row["runs"][-1]["text"].rstrip()
    return _column_major_order(rows, page.get_width())


def _column_major_order(items: list[dict[str, Any]], page_width: float) -> list[dict[str, Any]]:
    """Use column-major order only when two or three substantial columns are evident."""

    def key(item: dict[str, Any]) -> tuple[float, float]:
        return item["bbox"][1], item["bbox"][0]

    def attempt(
        zones: list[tuple[float, float]], minimum_width: float
    ) -> list[dict[str, Any]] | None:
        evidence = [
            [
                item
                for item in items
                if item["bbox"][0] >= left
                and item["bbox"][2] <= right
                and item["bbox"][2] - item["bbox"][0] >= minimum_width
            ]
            for left, right in zones
        ]
        if any(len(column) < 2 for column in evidence):
            return None
        band_top = max(min(item["bbox"][1] for item in column) for column in evidence)
        band_bottom = min(max(item["bbox"][3] for item in column) for column in evidence)
        if band_bottom <= band_top:
            return None
        before = [item for item in items if item["bbox"][3] < band_top]
        columns = []
        for column_number, (left, right) in enumerate(zones):
            column = [
                item
                for item in items
                if item["bbox"][1] <= band_bottom
                and item["bbox"][0] >= left
                and item["bbox"][2] <= right
                and item not in before
            ]
            for item in column:
                item["_column"] = column_number
            columns.append(column)
        used = {id(item) for item in before + [item for column in columns for item in column]}
        after = [item for item in items if id(item) not in used]
        return (
            sorted(before, key=key)
            + [item for column in columns for item in sorted(column, key=key)]
            + sorted(after, key=key)
        )

    three = attempt(
        [
            (0, page_width * 0.31),
            (page_width * 0.345, page_width * 0.655),
            (page_width * 0.69, page_width),
        ],
        page_width * 0.12,
    )
    if three is not None:
        return three
    two = attempt([(0, page_width * 0.47), (page_width * 0.53, page_width)], page_width * 0.18)
    return two if two is not None else items


def _visual_rows(items: list[dict[str, Any]], body_size: float) -> list[list[dict[str, Any]]]:
    """Group separated objects that share a visual baseline."""
    rows: list[list[dict[str, Any]]] = []
    for item in items:
        center = (item["bbox"][1] + item["bbox"][3]) / 2
        if rows:
            previous = rows[-1]
            previous_center = sum(
                (part["bbox"][1] + part["bbox"][3]) / 2 for part in previous
            ) / len(previous)
            if abs(center - previous_center) <= body_size * 0.45:
                previous.append(item)
                continue
        rows.append([item])
    return rows


_PAGE_LABEL = re.compile(
    r"\b(?:pages?|pg|p|seite|página|pagina|pág|pag|side|sida|strona)\b\.?\s*:?\s*"
    r"(?:(?:no|nr)\.?\s*)?(\d+)\b(?![.,]\d)"
)
_PAGE_OF_TOTAL = re.compile(
    r"(?<![\w.,/])(\d+)\s*(?:/|\b(?:of|von|de|di|af|av|sur|van|z)\b)\s*(\d+)\b(?![.,/]\d)"
)
_LONE_PAGE_NUMBER = re.compile(r"(?:\d+|([-|\u2013\u2014\u00b7\u2022])\s*\d+\s*\1)")
_CURRENCY = (
    r"(?:[$\u00a3\u00a5\u20ac\u20b9]"
    r"|\b(?:usd|eur|gbp|chf|jpy|cny|inr|cad|aud|nzd|sek|nok|dkk|pln|czk|huf|brl)\b)"
)
_MONEY = re.compile(
    rf"{_CURRENCY}\s*:?\s*[-+]?\s*\(?\s*[-+]?\d|\d(?:[.,]-)?\s*\)?\s*(?:{_CURRENCY}|\(\s*{_CURRENCY}\s*\))"
)


def _margin(row: list[dict[str, Any]], page_height: float) -> tuple[str, float] | None:
    """Return the margin a row stands in and its distance to that page edge."""
    top = min(item["bbox"][1] for item in row)
    bottom = max(item["bbox"][3] for item in row)
    if top <= page_height * 0.12:
        return "top", top
    if bottom >= page_height * 0.88:
        return "bottom", page_height - bottom
    return None


def _page_number_spans(
    parts: list[tuple[str, dict[str, Any]]], text: str, page_width: float, page_count: int
) -> dict[tuple[int, int], int]:
    """Return where a row states its page number, and on how many pages it must do so.

    A number that only happens to grow with the pages, such as an amount, an invoice
    number or a chapter, is content.
    """
    spans = {match.span(1): 2 for match in _PAGE_LABEL.finditer(text)}
    for match in _PAGE_OF_TOTAL.finditer(text):
        if match.group() == text or int(match.group(2)) == page_count:
            spans[match.span(1)] = 2
    if _LONE_PAGE_NUMBER.fullmatch(text) and (match := re.search(r"\d+", text)):
        spans[match.span()] = 2
    if len(parts) > 1:
        # A running head has its page number alone at the other end of the line.
        ends = (
            (parts[0], parts[1][1]["bbox"][0] - parts[0][1]["bbox"][2], 0),
            (
                parts[-1],
                parts[-1][1]["bbox"][0] - parts[-2][1]["bbox"][2],
                len(text) - len(parts[-1][0]),
            ),
        )
        for (number, _), gap, start in ends:
            if (
                re.fullmatch(r"[0-9]{1,9}", number)
                and int(number) <= page_count
                and gap >= page_width * 0.2
            ):
                spans.setdefault((start, start + len(number)), 3)
    return spans


def _furniture_keys(
    row: list[dict[str, Any]],
    page_size: tuple[float, float],
    body_size: float,
    page_index: int,
    page_count: int,
) -> dict[str, int]:
    """Return the texts a margin row may repeat as, each with the pages it must stand on."""
    margin = _margin(row, page_size[1])
    parts = [(item["text"].strip().casefold(), item) for item in row if item["text"].strip()]
    if margin is None or not parts:
        return {}
    text = " ".join(part for part, _ in parts)
    spans = _page_number_spans(parts, text, page_size[0], page_count)
    unnumbered = text
    for (start, end), minimum in spans.items():
        if minimum == 2:
            unnumbered = unnumbered[:start] + "#" * (end - start) + unnumbered[end:]
    if _MONEY.search(unnumbered):
        return {}
    region = margin[0]
    keys = {f"{region}:{text}": 2}
    heading_sized = max(item["size"] for item in row) >= body_size * 1.3
    if heading_sized and not re.fullmatch(r"\W*(?:page\s+)?\d+(?:\s*(?:of|/)\s*\d+)?\W*", text):
        return keys
    # A page number keeps its distance to the page it stands on; other numbers do not.
    for (start, end), minimum in spans.items():
        offset = int(text[start:end]) - page_index
        keys[f"{region}:{text[:start]}<page{offset:+d}>{text[end:]}"] = minimum
    return keys


class _Below(NamedTuple):
    """What stands under a row in the top margin."""

    table: bool
    """Whether the row starts a table."""
    distances: list[float]
    """To the next row, and from there to the one after it; empty if the next row fits no column."""
    inside: bool
    """Whether the table ends in the margin."""
    texts: frozenset[str]


def _fits_columns(row: list[dict[str, Any]], header: list[dict[str, Any]], slack: float) -> bool:
    lefts = [item["bbox"][0] for item in header]
    for item in row:
        left, _, right, _ = item["bbox"]
        column = min(range(len(lefts)), key=lambda index: abs(lefts[index] - left))
        if abs(lefts[column] - left) > slack or right > min(
            (other for other in lefts if other > lefts[column]), default=math.inf
        ):
            return False
    return True


def _below(
    rows: list[list[dict[str, Any]]],
    index: int,
    page_height: float,
    body_size: float,
    texts: Iterable[str],
) -> _Below:
    row, following = rows[index], rows[index + 1 : index + 3]
    height = _is_simple_table(rows, index, body_size)
    distances: list[float] = []
    if following and len(row) > 1 and _fits_columns(following[0], row, body_size * 2.5):
        tops = [min(item["bbox"][1] for item in line) for line in (row, *following)]
        distances = [below - above for above, below in pairwise(tops)]
    inside = all(_margin(line, page_height) for line in rows[index : index + max(height, 2)])
    return _Below(height > 0, distances, inside, frozenset(texts))


def _is_table_header(found: list[_Below], body_size: float) -> bool:
    """Tell the repeated header of a table from a running head above one.

    A running head stands further from the rows below than they do from each other.
    Where the row below repeats as well, that row is the header, so less tells them apart.
    """
    fitting = [below for below in found if below.distances]
    # A section row or the end of the table may follow the header on some pages.
    if len(fitting) * 2 < len(found) or not any(below.table for below in fitting):
        return False
    counts = Counter(text for below in found for text in below.texts)
    # The last page may hold a single row, which has no distance to another one.
    usual = max(below.distances[1] for below in fitting if below.table)
    for below in fitting:
        repeats = any(counts[text] > 1 for text in below.texts)
        next_distance = below.distances[1] if len(below.distances) > 1 else usual
        extra = below.distances[0] - next_distance
        if extra > body_size * (0.5 if repeats else 1) or (repeats and below.inside):
            return False
    return True


def _repeated_furniture(
    rows_by_page: list[list[list[dict[str, Any]]]],
    page_sizes: list[tuple[float, float]],
    body_size: float,
    page_count: int,
) -> set[int]:
    """Return the ids of the margin rows that repeat at the same place on several pages."""
    places: dict[str, list[tuple[float, int, int]]] = {}
    minimums: dict[str, int] = {}
    literal: set[str] = set()

    def keys_of(page_index: int, row: list[dict[str, Any]]) -> dict[str, int]:
        return _furniture_keys(row, page_sizes[page_index], body_size, page_index, page_count)

    for page_index, rows in enumerate(rows_by_page):
        for index, row in enumerate(rows):
            margin = _margin(row, page_sizes[page_index][1])
            keys = keys_of(page_index, row)
            if not keys or margin is None:
                continue
            if margin[0] == "top" and len(row) > 1:
                literal.add(next(iter(keys)))
            for key, minimum in keys.items():
                places.setdefault(key, []).append((margin[1], page_index, index))
                minimums[key] = minimum

    def below(page_index: int, index: int) -> _Below:
        rows = rows_by_page[page_index]
        texts: Iterable[str] = ()
        if index + 1 < len(rows):
            following = rows[index + 1]
            plain = " ".join(item["text"].strip() for item in following).casefold()
            texts = {plain, *keys_of(page_index, following)}
        return _below(rows, index, page_sizes[page_index][1], body_size, texts)

    furniture: set[int] = set()
    for key, found in places.items():
        found.sort()
        group: list[tuple[float, int, int]] = []
        for place in [*found, None]:
            if place is not None and (not group or place[0] - group[-1][0] <= body_size * 0.3):
                group.append(place)
                continue
            if len({page for _, page, _ in group}) >= minimums[key] and not (
                key in literal
                and _is_table_header([below(page, index) for _, page, index in group], body_size)
            ):
                furniture.update(id(rows_by_page[page][index]) for _, page, index in group)
            group = [place] if place is not None else []
    return furniture


_FOOTNOTE_DEFINITION = re.compile(r"^(\d{1,3})[.)]?\s+(.{3,})$")


def _footnote_definitions(
    rows: list[list[dict[str, Any]]], page_height: float, body_size: float, referenced: set[str]
) -> tuple[dict[str, str], dict[str, set[int]]]:
    definitions = {}
    definition_rows: dict[str, set[int]] = {}
    for index, row in enumerate(rows):
        if len(row) != 1 or row[0]["bbox"][1] < page_height * 0.72:
            continue
        match = _FOOTNOTE_DEFINITION.match(row[0]["text"].strip())
        if match:
            parts = [match.group(2).strip()]
            rows_for_definition = {id(row)}
            previous = row[0]
            for following_row in rows[index + 1 :]:
                if len(following_row) != 1:
                    break
                following = following_row[0]
                gap = following["bbox"][1] - previous["bbox"][3]
                next_definition = _FOOTNOTE_DEFINITION.match(following["text"].strip())
                if (
                    (next_definition and next_definition.group(1) in referenced)
                    or gap < 0
                    or gap > body_size * 0.8
                    or abs(following["bbox"][0] - row[0]["bbox"][0]) > body_size * 2
                ):
                    break
                parts.append(following["text"].strip())
                rows_for_definition.add(id(following_row))
                previous = following
            definitions[match.group(1)] = " ".join(parts)
            definition_rows[match.group(1)] = rows_for_definition
    return definitions, definition_rows


def _footnote_references(items: list[dict[str, Any]]) -> set[str]:
    """Return numeric labels carried by clearly raised, smaller text runs."""
    labels = set()
    for item in items:
        normal_centers = [
            (run["bbox"][1] + run["bbox"][3]) / 2
            for run in item["runs"]
            if run["size"] >= item["size"] * 0.9 and len(run["text"].strip()) > 1
        ]
        if not normal_centers:
            continue
        baseline_center = statistics.median(normal_centers)
        for run in item["runs"]:
            label = run["text"].strip()
            center = (run["bbox"][1] + run["bbox"][3]) / 2
            if (
                re.fullmatch(r"\d{1,3}", label)
                and run["size"] <= item["size"] * 0.8
                and center < baseline_center
            ):
                labels.add(label)
    return labels


def _text_nodes(text: str, gaps: list[tuple[int, bool]]) -> list[dict[str, Any]]:
    """Return the text as nodes, with an empty one after the space of each column gap.

    The space is a node of its own only if no other text stands in the gap.
    """
    starts = [match.start() for match in re.finditer(r"\S+", text)]
    nodes = []
    done = 0
    # The text can have lost its first words, such as the marker of a list item.
    for start, clear in sorted((starts[-gap], clear) for gap, clear in gaps if gap < len(starts)):
        before = text[done:start]
        words = before.rstrip()
        nodes += [words, before[len(words) :], ""] if clear else [before, ""]
        done = start
    return [{"type": "text", "text": part} for part in [*nodes, text[done:]]]


def _content(
    item: dict[str, Any],
    *,
    styled: bool = True,
    suppress_italic: bool = False,
    footnotes: dict[str, str] | None = None,
    emitted: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not styled:
        return [{"type": "text", "text": item["text"].strip()}]
    result: list[dict[str, Any]] = []
    normal_centers = [
        (run["bbox"][1] + run["bbox"][3]) / 2
        for run in item["runs"]
        if run["size"] >= item["size"] * 0.9 and len(run["text"].strip()) > 1
    ]
    baseline_center = statistics.median(normal_centers) if normal_centers else None

    def append(node: dict[str, Any]) -> None:
        if result and result[-1]["type"] == node["type"] == "text":
            result[-1]["text"] += node["text"]
        else:
            result.append(node)

    for run in item["runs"]:
        raw_text = run["text"]
        if not raw_text:
            continue
        decorated = bool(
            run["bold"]
            or run["italic"]
            or run.get("underline")
            or run.get("highlight")
            or run.get("url")
            or (baseline_center is not None and run["size"] <= item["size"] * 0.8)
        )
        leading = raw_text[: len(raw_text) - len(raw_text.lstrip())] if decorated else ""
        trailing = raw_text[len(raw_text.rstrip()) :] if decorated else ""
        text = raw_text.strip() if decorated else raw_text
        if leading:
            append({"type": "text", "text": leading})
        if not text:
            continue
        nodes = _text_nodes(text, run.get("gaps", []))
        if baseline_center is not None and run["size"] <= item["size"] * 0.8:
            center = (run["bbox"][1] + run["bbox"][3]) / 2
            kind = "superscript" if center < baseline_center else "subscript"
            if kind == "superscript" and footnotes and text.strip() in footnotes:
                nodes = [{"type": "text", "text": footnotes[text.strip()]}]
                nodes = [{"type": "footnote", "children": nodes}]
                if emitted is not None:
                    emitted.add(text.strip())
            else:
                nodes = [{"type": kind, "children": nodes}]
        elif run["italic"] and not suppress_italic:
            nodes = [{"type": "emphasis", "children": nodes}]
        if run["bold"]:
            nodes = [{"type": "strong", "children": nodes}]
        if run.get("underline"):
            nodes = [{"type": "underline", "children": nodes}]
        if run.get("highlight"):
            nodes = [{"type": "highlight", "children": nodes}]
        if run.get("url"):
            nodes = [{"type": "link", "url": run["url"], "children": nodes}]
        append(nodes[0])
        result.extend(nodes[1:])
        if trailing:
            append({"type": "text", "text": trailing})
    return result


def _place(item: dict[str, Any]) -> list[float]:
    """Return the bounds of an item as the page shows them; the vertical axis points up."""
    left, bottom, right, top = zip(*(run["place"] for run in item["runs"]), strict=True)
    return [min(left), min(bottom), max(right), max(top)]


class _Places:
    """The items of a page with their places, found by height without a scan of the page."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        groups: dict[int, list[tuple[dict[str, Any], list[float]]]] = {}
        for item in items:
            place = _place(item)
            if all(map(math.isfinite, place)):
                # Items of a similar height share a group, so one tall item slows no search.
                groups.setdefault(math.frexp(place[3] - place[1])[1], []).append((item, place))
        self._groups = []
        for group in groups.values():
            group.sort(key=lambda entry: entry[1][1])
            tallest = max(place[3] - place[1] for _, place in group)
            self._groups.append((tallest, [place[1] for _, place in group], group))

    def between(self, low: float, high: float) -> Iterator[tuple[dict[str, Any], list[float]]]:
        """Yield the items that can reach into the given heights."""
        for tallest, bottoms, group in self._groups:
            yield from group[bisect_left(bottoms, low - tallest) : bisect_left(bottoms, high)]


def _beside(first: list[float], second: list[float]) -> bool:
    """Tell whether two places share a line, such as a text and its raised number."""
    overlap = min(first[3], second[3]) - max(first[1], second[1])
    return overlap > min(first[3] - first[1], second[3] - second[1]) * 0.25


def _column_gap(
    row: list[dict[str, Any]],
    index: int,
    places: _Places,
    body_size: float,
) -> bool:
    """Tell whether a column gap stands between an item of a row and the item before it.

    The page decides, whatever the order of drawing: no other text may stand in the
    gap, and none may touch the two items unless the row names it there.
    """
    before, after = row[index - 1 : index + 1]
    first, second = _place(before), _place(after)
    # The width of a character covers spaced letters, the height a font whose
    # own matrix sets its size.
    widest = max(
        max(
            max(run["em"] for run in item["runs"]) * 1.5,
            (place[3] - place[1]) * 1.5,
            (place[2] - place[0]) / max(1, len(item["text"])) * 2,
        )
        for item, place in ((before, first), (after, second))
    )
    height = max(body_size, first[3] - first[1], second[3] - second[1])
    apart = abs(first[1] + first[3] - second[1] - second[3]) / 2
    if not (second[0] - first[2] >= widest and apart <= height * 0.45):
        return False
    # Outside the gap only text about a word space away can belong to an item. Spaced
    # letters widen that space too.
    spaced = any(
        place[2] - place[0] > max(run["em"] for run in item["runs"]) * 0.6 * len(item["text"])
        for item, place in ((before, first), (after, second))
    )
    near = widest if spaced else widest / 2
    known = {id(before), id(after)}
    outer_left = id(row[index - 2]) if index > 1 else None
    outer_right = id(row[index + 1]) if index + 1 < len(row) else None
    for item, place in places.between(min(first[1], second[1]), max(first[3], second[3])):
        if place[2] <= first[0] - near or place[0] >= second[2] + near or id(item) in known:
            continue
        if not (_beside(place, first) or _beside(place, second)):
            continue
        left_of_row = id(item) == outer_left and place[2] <= first[0]
        right_of_row = id(item) == outer_right and place[0] >= second[2]
        if not (left_of_row or right_of_row):
            return False
    return True


def _row_content(
    row: list[dict[str, Any]],
    places: _Places,
    body_size: float,
    *,
    footnotes: dict[str, str],
    emitted: set[str],
) -> list[dict[str, Any]]:
    """Join the items of a row with spaces.

    An empty text node follows the space of a column gap between two styled nodes.
    It tells the gap from a word space and adds nothing to the text.
    """
    content: list[dict[str, Any]] = []
    for index, item in enumerate(row):
        nodes = _content(item, footnotes=footnotes, emitted=emitted)
        if content:
            styled = nodes and "text" not in (content[-1]["type"], nodes[0]["type"])
            content.append({"type": "text", "text": " "})
            if styled and _column_gap(row, index, places, body_size):
                content.append({"type": "text", "text": ""})
        content.extend(nodes)
    return content


def _without_prefix(item: dict[str, Any], length: int) -> dict[str, Any]:
    """Drop leading characters from an item while keeping its remaining styled runs."""
    runs = []
    remaining = length
    for run in item["runs"]:
        if remaining < len(run["text"]):
            runs.append({**run, "text": run["text"][remaining:]})
        remaining = max(0, remaining - len(run["text"]))
    return {**item, "text": item["text"][length:], "runs": runs}


def _join_lines(first: dict[str, Any], following: dict[str, Any]) -> None:
    separator = "" if first["text"].endswith((" ", "-")) else " "
    first["text"] += separator + following["text"]
    runs = following["runs"]
    if runs and separator:
        runs[0] = {**runs[0], "text": separator + runs[0]["text"]}
    first["runs"].extend(runs)
    first["bbox"][2] = max(first["bbox"][2], following["bbox"][2])
    first["bbox"][3] = following["bbox"][3]


def _heading_levels(rows: list[list[dict[str, Any]]], body_size: float) -> dict[float, int]:
    sizes = sorted(
        {
            round(row[0]["size"], 1)
            for row in rows
            if len(row) == 1 and row[0]["size"] >= body_size * 1.3 and len(row[0]["text"]) <= 180
        },
        reverse=True,
    )
    return {size: min(index + 1, 6) for index, size in enumerate(sizes)}


def _is_simple_table(rows: list[list[dict[str, Any]]], start: int, body_size: float) -> int:
    width = len(rows[start])
    if width < 2:
        return 0
    reference = [item["bbox"][0] for item in rows[start]]
    end = start
    while end < len(rows) and len(rows[end]) == width:
        positions = [item["bbox"][0] for item in rows[end]]
        if any(
            abs(left - expected) > body_size * 2.5
            for left, expected in zip(positions, reference, strict=True)
        ):
            break
        end += 1
    return end - start if end - start >= 3 else 0


def _enclosing_cell(item: dict[str, Any], paths: list[list[float]]) -> list[float] | None:
    candidates = [
        path
        for path in paths
        if _inside(item["bbox"], path, tolerance=1.5)
        and path[2] - path[0] > item["bbox"][2] - item["bbox"][0] + 2
        and path[3] - path[1] > item["bbox"][3] - item["bbox"][1] + 2
    ]
    return (
        min(candidates, key=lambda path: (path[2] - path[0]) * (path[3] - path[1]))
        if candidates
        else None
    )


def _fills_grid(rows: list[list[Any]], width: int) -> bool:
    """Whether the cells cover every column of every row exactly once."""
    spans = {"colspan": 1, "rowspan": 1}
    grid = [
        [{**spans, **cell} if isinstance(cell, dict) else spans for cell in row] for row in rows
    ]
    try:
        _validate_table_grid(grid, width, "rows")
    except DocumentError:
        return False
    return True


def _bordered_spanning_table(
    rows: list[list[dict[str, Any]]], start: int, body_size: float, paths: list[list[float]]
) -> tuple[int, dict[str, Any]] | None:
    if len(rows[start]) < 2:
        return None
    candidate_rows = []
    index = start
    previous_bottom = None
    while index < len(rows):
        row = rows[index]
        if (
            previous_bottom is not None
            and min(item["bbox"][1] for item in row) - previous_bottom > body_size * 2.5
        ):
            break
        regions = [_enclosing_cell(item, paths) for item in row]
        if any(region is None for region in regions):
            break
        candidate_rows.append((row, regions))
        previous_bottom = max(item["bbox"][3] for item in row)
        index += 1
    if len(candidate_rows) < 3:
        return None
    header, header_regions = candidate_rows[0]
    if len(header_regions) != len(header):
        return None
    header_regions = sorted(header_regions, key=lambda region: region[0])  # type: ignore[index]
    centers = [(region[0] + region[2]) / 2 for region in header_regions]  # type: ignore[index]
    row_centers = [
        sum((item["bbox"][1] + item["bbox"][3]) / 2 for item in row) / len(row)
        for row, _ in candidate_rows
    ]
    body_rows = []
    merged = [0] * len(centers)  # how many more rows the cells above reach into
    found_span = False
    for row_index, (row, regions) in enumerate(candidate_rows[1:], 1):
        cells = []
        covered: set[int] = set()
        for item, region in sorted(zip(row, regions, strict=True), key=lambda pair: pair[1][0]):  # type: ignore[index]
            assert region is not None
            columns = [
                column for column, center in enumerate(centers) if region[0] <= center <= region[2]
            ]
            # Two cells of one row claiming a grid column means this is not a grid.
            if not columns or covered.intersection(columns):
                return None
            covered.update(columns)
            colspan = len(columns)
            rowspan = sum(
                1 for center in row_centers[row_index:] if region[1] <= center <= region[3]
            )
            cell: Any = _content(item)
            if rowspan > 1 or colspan > 1:
                found_span = True
                cell = {"content": cell}
                if rowspan > 1:
                    cell["rowspan"] = rowspan
                if colspan > 1:
                    cell["colspan"] = colspan
            cells.append((columns[0], cell))
            for column in columns:
                merged[column] = rowspan
        # A cell without text left no trace so far.
        cells += [(n, []) for n in range(len(centers)) if n not in covered and not merged[n]]
        merged = [max(0, rows_left - 1) for rows_left in merged]
        body_rows.append([cell for _, cell in sorted(cells, key=lambda pair: pair[0])])
    if not found_span or not _fills_grid(body_rows, len(header)):
        return None
    return len(candidate_rows), {
        "type": "table",
        "headers": [_content(item, styled=False) for item in header],
        "alignments": _table_alignments([row for row, _ in candidate_rows], body_size)
        if all(len(row) == len(header) for row, _ in candidate_rows)
        else ["left"] * len(header),
        "rows": body_rows,
    }


def _table_alignments(rows: list[list[dict[str, Any]]], body_size: float) -> list[str]:
    """Infer column alignment only when one geometric edge is clearly more stable."""
    result = []
    for column in zip(*rows, strict=True):
        lefts = [item["bbox"][0] for item in column]
        rights = [item["bbox"][2] for item in column]
        centers = [(left + right) / 2 for left, right in zip(lefts, rights, strict=True)]
        spreads = {
            "left": max(lefts) - min(lefts),
            "right": max(rights) - min(rights),
            "center": max(centers) - min(centers),
        }
        best = min(spreads, key=spreads.get)  # type: ignore[arg-type]
        alternatives = sorted(spreads.values())
        confident = (
            alternatives[0] <= body_size * 0.4
            and alternatives[1] - alternatives[0] >= body_size * 0.25
        )
        result.append(best if confident else "left")
    return result


def _inside(inner: list[float], outer: list[float], tolerance: float = 1.0) -> bool:
    return (
        inner[0] >= outer[0] - tolerance
        and inner[1] >= outer[1] - tolerance
        and inner[2] <= outer[2] + tolerance
        and inner[3] <= outer[3] + tolerance
    )


def _asset_source(target: Path, base: Path | None) -> str:
    """Spell an asset path the way the output document has to refer to it."""
    if base is not None:
        try:
            return Path(os.path.relpath(target, base)).as_posix()
        except ValueError:  # Another Windows drive has no relative path.
            return target.resolve().as_uri()
    return f"{target.parent.name}/{target.name}"


def _vector_figure_regions(
    page: pdfium.PdfPage,
    items: list[dict[str, Any]],
    body_size: float,
    output_dir: Path | None,
    page_number: int,
    asset_base: Path | None = None,
) -> list[dict[str, Any]]:
    """Preserve obvious multi-part vector artwork as cropped local PNG figures."""
    if output_dir is None:
        return []
    page_width, page_height = page.get_size()
    paths = _page_paths(page)
    candidates = []
    for bounds in paths:
        width = bounds[2] - bounds[0]
        height = bounds[3] - bounds[1]
        enclosed = [path for path in paths if _inside(path, bounds)]
        labels = [item for item in items if _inside(item["bbox"], bounds)]
        if (
            width >= page_width * 0.35
            # A frame around the whole page is no figure; its text is the document.
            and not (width >= page_width * 0.95 and height >= page_height * 0.95)
            and height >= body_size * 4
            and len(enclosed) >= 5
            and len(labels) >= 2
            and not all(label["monospace"] for label in labels)
        ):
            candidates.append((bounds, labels))
    # Keep outer regions only; nested paths are components of the same figure.
    regions = [
        candidate
        for candidate in candidates
        if not any(
            candidate[0] != other[0] and _inside(candidate[0], other[0]) for other in candidates
        )
    ]
    if not regions:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    bitmap = page.render(scale=2, rev_byteorder=True)
    try:
        page_image = bitmap.to_pil().convert("RGB")
    finally:
        bitmap.close()
    result = []
    for figure_number, (bounds, labels) in enumerate(regions, 1):
        padding = body_size * 0.3
        crop = [
            max(0, int((bounds[0] - padding) * 2)),
            max(0, int((bounds[1] - padding) * 2)),
            min(page_image.width, int((bounds[2] + padding) * 2 + 0.999)),
            min(page_image.height, int((bounds[3] + padding) * 2 + 0.999)),
        ]
        if crop[0] >= crop[2] or crop[1] >= crop[3]:  # A form can put it outside the page.
            continue
        target = output_dir / f"page-{page_number}-vector-{figure_number}.png"
        page_image.crop(tuple(crop)).save(target)
        alt = ", ".join(label["text"].strip() for label in labels if label["text"].strip())
        result.append(
            {
                "bbox": bounds,
                "labels": True,
                "block": {
                    "type": "figure",
                    "src": _asset_source(target, asset_base),
                    "alt": alt,
                },
            }
        )
    return result


def _image_digest(image: Any) -> str:
    # The bytes alone do not tell a 10 x 20 image from a 20 x 10 one.
    return hashlib.sha256(f"{image.mode}:{image.size}:".encode() + image.tobytes()).hexdigest()


def _raster_figure_regions(
    page: pdfium.PdfPage,
    output_dir: Path | None,
    page_number: int,
    assets: dict[str, Path],
    asset_base: Path | None = None,
) -> list[dict[str, Any]]:
    """Extract each placed raster object together with its document position."""
    if output_dir is None:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    height = page.get_height()
    result = []
    for figure_number, item in enumerate(
        page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,), max_depth=8), 1
    ):
        bitmap = item.get_bitmap(render=True, scale_to_original=True)
        try:
            image = bitmap.to_pil().convert("RGB")
        finally:
            bitmap.close()
        digest = _image_digest(image)
        target = assets.get(digest)
        if target is None:
            target = output_dir / f"page-{page_number}-raster-{figure_number}.png"
            image.save(target)
            assets[digest] = target
        result.append(
            {
                "bbox": _from_top(_page_bounds(item), height),
                "block": {
                    "type": "figure",
                    "src": _asset_source(target, asset_base),
                    "alt": "",
                },
            }
        )
    return result


def _attach_figure_captions(
    figures: list[dict[str, Any]], rows: list[list[dict[str, Any]]], body_size: float
) -> set[int]:
    consumed: set[int] = set()
    for figure in figures:
        bottom = figure["bbox"][3]
        candidates = [
            row
            for row in rows
            if id(row) not in consumed
            and len(row) == 1
            and 0 <= row[0]["bbox"][1] - bottom <= body_size * 1.8
        ]
        if not candidates:
            continue
        row = min(candidates, key=lambda value: value[0]["bbox"][1])
        item = row[0]
        is_caption = bool(re.match(r"^(?:figure|fig\.)\s*\d*\s*[:.]", item["text"], re.I)) or (
            item["runs"] and all(run["italic"] for run in item["runs"] if run["text"].strip())
        )
        if is_caption:
            figure["block"]["caption"] = _content(item, suppress_italic=True)
            consumed.add(id(row))
    return consumed


def _infer_code_language(text: str) -> str | None:
    """Return a language only for combinations of strongly identifying syntax."""
    if re.search(r"<\?php\b", text, re.I) or (
        re.search(r"\$[A-Za-z_]\w*", text)
        and re.search(r"\b(?:function|class|namespace|use)\b|->|::", text)
    ):
        return "php"
    if re.search(r"^\s*(?:async\s+)?def\s+[A-Za-z_]\w*\s*\([^\n]*\)\s*:", text, re.M):
        return "python"
    if re.search(r"\b(?:const|let|var)\s+[A-Za-z_$]", text) and re.search(
        r"=>|\b(?:function|import|export)\b", text
    ):
        return "javascript"
    if re.search(r"^\s*SELECT\b", text, re.I | re.M) and re.search(r"\bFROM\b", text, re.I):
        return "sql"
    if text.lstrip().startswith("#!") and re.search(r"\b(?:ba|z|fi)?sh\b", text.splitlines()[0]):
        return "bash"
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        pass
    else:
        if isinstance(parsed, (dict, list)):
            return "json"
    return None


def _contains_inline(value: Any, kind: str) -> bool:
    if isinstance(value, list):
        return any(_contains_inline(item, kind) for item in value)
    if not isinstance(value, dict):
        return False
    return value.get("type") == kind or any(_contains_inline(item, kind) for item in value.values())


def _contains_internal_link(value: Any) -> bool:
    if isinstance(value, list):
        return any(_contains_internal_link(item) for item in value)
    if not isinstance(value, dict):
        return False
    return bool(re.fullmatch(r"#page-\d+", value.get("url", ""))) or any(
        _contains_internal_link(item) for item in value.values()
    )


def _block_pages(blocks: list[dict[str, Any]], first_page: int) -> list[int]:
    """Return the source page of every block, counting a break to the page it ends."""
    pages = []
    page = first_page
    for block in blocks:
        pages.append(page)
        page += block["type"] == "page_break"
    return pages


def _inference_provenance(blocks: list[dict[str, Any]], pages: list[int]) -> list[dict[str, Any]]:
    result = []
    for index, (block, page) in enumerate(zip(blocks, pages, strict=True)):
        warnings = []
        if block["type"] == "code_block" and block.get("language"):
            warnings.append("code language inferred from strongly identifying syntax")
        if block["type"] == "table":
            if any(value != "left" for value in block.get("alignments", [])):
                warnings.append("table alignment inferred from stable visual edges")
            if block.get("caption"):
                warnings.append("table caption associated by proximity and explicit label")
        if block["type"] == "figure":
            kind = "vector crop" if "-vector-" in block["src"] else "placed raster object"
            warnings.append(f"figure preserved from {kind}")
            if block.get("caption"):
                warnings.append("figure caption associated by proximity and explicit styling")
        if _contains_inline(block, "footnote"):
            warnings.append("footnote paired from superscript reference and bottom definition")
        if _contains_internal_link(block):
            warnings.append("internal link resolved to a generated page heading anchor")
        if block.get("id", "").startswith("page-"):
            warnings.append("page heading anchor generated for an internal PDF destination")
        if warnings:
            result.append(
                {
                    "block": index,
                    "page": page,
                    "confidence": 0.9,
                    "warnings": warnings,
                }
            )
    return result


def _plain(nodes: list[dict[str, Any]]) -> str:
    return "".join(node.get("text", "") + _plain(node.get("children", [])) for node in nodes)


def _caption_key(table: dict[str, Any]) -> str:
    text = _plain(table["caption"]).casefold()
    return re.sub(
        r"[\s,;:|/(\[\u00b7\u2013\u2014-]*\b(?:continued|cont(?:inuation|'d|d)?)\b[\s.)\]]*$",
        "",
        text,
    ).strip(" .")


def _merge_continued_tables(blocks: list[dict[str, Any]], pages: list[int]) -> int:
    merged = 0
    index = 0
    while index + 2 < len(blocks):
        first, boundary, following = blocks[index : index + 3]
        if (
            first["type"] == following["type"] == "table"
            and boundary["type"] == "page_break"
            and first["headers"] == following["headers"]
            and first.get("alignments") == following.get("alignments")
            and (
                "caption" not in first
                or "caption" not in following
                or _caption_key(first) == _caption_key(following)
            )
        ):
            first["rows"].extend(following["rows"])
            if "caption" not in first and "caption" in following:
                first["caption"] = following["caption"]
            del blocks[index + 1 : index + 3]
            del pages[index + 1 : index + 3]
            merged += 1
            continue
        index += 1
    return merged


def _anchor_unheaded_target_pages(
    blocks: list[dict[str, Any]], target_pages: set[int], anchored_pages: set[int], first_page: int
) -> None:
    page = first_page
    for block in blocks:
        if block["type"] == "page_break":
            page += 1
            continue
        if (
            page in target_pages
            and page not in anchored_pages
            and block["type"] in {"paragraph", "figure"}
        ):
            block["id"] = f"page-{page}"
            anchored_pages.add(page)


def _drop_unanchored_links(value: Any, urls: set[str]) -> int:
    """Replace links to pages without an anchor by their content."""
    if isinstance(value, dict):
        return sum(_drop_unanchored_links(entry, urls) for entry in value.values())
    if not isinstance(value, list) or not urls:
        return 0
    dropped = sum(_drop_unanchored_links(entry, urls) for entry in value)
    for index in range(len(value) - 1, -1, -1):
        if isinstance(value[index], dict) and value[index].get("url") in urls:
            value[index : index + 1] = value[index]["children"]
            dropped += 1
    return dropped


def _unordered_list_height(
    rows: list[list[dict[str, Any]]], start: int, body_size: float, left_margin: float
) -> int:
    if len(rows[start]) != 1:
        return 0
    first = rows[start][0]
    if first.get("_column", 0) > 0:
        return 0
    if first["bbox"][0] - left_margin < body_size or first["size"] > body_size * 1.12:
        return 0
    end = start + 1
    previous = first
    while end < len(rows) and len(rows[end]) == 1:
        item = rows[end][0]
        gap = item["bbox"][1] - previous["bbox"][1]
        if (
            abs(item["bbox"][0] - first["bbox"][0]) > body_size * 0.4
            or item["size"] > body_size * 1.12
            or gap > body_size * 1.6
            or re.match(r"^\d+[.)]\s*", item["text"])
        ):
            break
        previous = item
        end += 1
    return end - start if end - start >= 3 else 0


def extract_text_pdf(
    path: Path,
    start: int = 1,
    end: int | None = None,
    assets_dir: Path | None = None,
    asset_base: Path | None = None,
    *,
    gaps: bool = False,
) -> dict[str, Any]:
    document = pdfium.PdfDocument(path)
    try:
        pages = list(_range(document, start, end))
        objects = _document_objects(document, pages, gaps=gaps)
        dropped_internal_links = _drop_out_of_range_internal_links(objects, pages)
        sizes = [
            item["size"]
            for index, page in enumerate(objects)
            for item in page
            if document[pages[index]].get_height() * 0.12
            <= (item["bbox"][1] + item["bbox"][3]) / 2
            <= document[pages[index]].get_height() * 0.88
        ]
        body_size = statistics.median(sizes) if sizes else 11.0
        blocks = []
        all_rows = [_visual_rows(page, body_size) for page in objects]
        places_by_page = [_Places(page) for page in objects]
        paths_by_page = [_page_paths(document[number]) for number in pages]
        page_heights = [document[number].get_height() for number in pages]
        page_sizes = [document[number].get_size() for number in pages]
        repeated_furniture = _repeated_furniture(all_rows, page_sizes, body_size, len(document))
        referenced_footnotes = {label for page in objects for label in _footnote_references(page)}
        page_footnotes = [
            _footnote_definitions(rows, page_heights[index], body_size, referenced_footnotes)
            for index, rows in enumerate(all_rows)
        ]
        footnote_counts: dict[str, int] = {}
        for definitions, _ in page_footnotes:
            for label in definitions:
                footnote_counts[label] = footnote_counts.get(label, 0) + 1
        document_footnotes = {
            label: text
            for definitions, _ in page_footnotes
            for label, text in definitions.items()
            if footnote_counts[label] == 1 and label in referenced_footnotes
        }
        column_pages = {
            pages[index] + 1: max(item.get("_column", 0) for item in page) + 1
            for index, page in enumerate(objects)
            if any("_column" in item for item in page)
        }
        raster_assets: dict[str, Path] = {}
        figure_regions = [
            sorted(
                _vector_figure_regions(
                    document[number],
                    objects[index],
                    body_size,
                    assets_dir,
                    number + 1,
                    asset_base,
                )
                + _raster_figure_regions(
                    document[number], assets_dir, number + 1, raster_assets, asset_base
                ),
                key=lambda region: (region["bbox"][1], region["bbox"][0]),
            )
            for index, number in enumerate(pages)
        ]
        heading_levels = _heading_levels([row for page in all_rows for row in page], body_size)
        target_pages = {
            int(run["url"].removeprefix("#page-"))
            for page in objects
            for item in page
            for run in item["runs"]
            if re.fullmatch(r"#page-\d+", run.get("url", ""))
        }
        anchored_pages: set[int] = set()
        last_heading_level = 0
        ordered = re.compile(r"^(\d+)(?:\)|\.(?!\d))\s*(.+)$")
        emitted_footnotes: set[str] = set()
        # A definition stays in the document unless a reference carries its text.
        held_definitions: list[tuple[str, dict[str, Any]]] = []
        for page_index, rows in enumerate(all_rows):
            if page_index:
                blocks.append({"type": "page_break"})
            left_margin = min(
                (
                    row[0]["bbox"][0]
                    for row in rows
                    if len(row) == 1 and row[0]["size"] <= body_size * 1.12
                ),
                default=0.0,
            )
            index = 0
            emitted_figures: set[int] = set()
            footnotes = document_footnotes
            footnote_rows = {
                row: label
                for label, rows_for_definition in page_footnotes[page_index][1].items()
                if label in document_footnotes
                for row in rows_for_definition
            }
            caption_rows = _attach_figure_captions(figure_regions[page_index], rows, body_size)
            while index < len(rows):
                row = rows[index]
                if id(row) in caption_rows:
                    index += 1
                    continue
                if label := footnote_rows.get(id(row)):
                    if held_definitions and held_definitions[-1][0] == label:
                        held_definitions[-1][1]["content"].append({"type": "text", "text": " "})
                    else:
                        blocks.append({"type": "paragraph", "content": []})
                        held_definitions.append((label, blocks[-1]))
                    held_definitions[-1][1]["content"].extend(_content(row[0]))
                    index += 1
                    continue
                row_top = min(item["bbox"][1] for item in row)
                for figure_index, region in enumerate(figure_regions[page_index]):
                    if figure_index not in emitted_figures and region["bbox"][3] < row_top:
                        blocks.append(region["block"])
                        emitted_figures.add(figure_index)
                if id(row) in repeated_furniture:
                    index += 1
                    continue
                figure = next(
                    (
                        region
                        for region in figure_regions[page_index]
                        # Only the text of a vector figure stays, as its description.
                        if region.get("labels")
                        and any(_inside(item["bbox"], region["bbox"]) for item in row)
                    ),
                    None,
                )
                if figure is not None:
                    figure_index = figure_regions[page_index].index(figure)
                    if figure_index not in emitted_figures:
                        blocks.append(figure["block"])
                        emitted_figures.add(figure_index)
                    index += 1
                    continue
                table_height = _is_simple_table(rows, index, body_size)
                if table_height:
                    table_rows = rows[index : index + table_height]
                    table = {
                        "type": "table",
                        "headers": [_content(item, styled=False) for item in table_rows[0]],
                        "alignments": _table_alignments(table_rows, body_size),
                        "rows": [
                            [
                                _content(item, footnotes=footnotes, emitted=emitted_footnotes)
                                for item in table_row
                            ]
                            for table_row in table_rows[1:]
                        ],
                    }
                    caption_index = index + table_height
                    if caption_index < len(rows) and len(rows[caption_index]) == 1:
                        caption = rows[caption_index][0]
                        gap = caption["bbox"][1] - max(item["bbox"][3] for item in table_rows[-1])
                        if gap <= body_size * 1.8 and re.match(
                            r"^table\s*\d*\s*[:.]", caption["text"], re.I
                        ):
                            table["caption"] = _content(caption, suppress_italic=True)
                            table_height += 1
                    blocks.append(table)
                    index += table_height
                    continue
                spanning = _bordered_spanning_table(
                    rows, index, body_size, paths_by_page[page_index]
                )
                if spanning is not None:
                    table_height, table = spanning
                    blocks.append(table)
                    index += table_height
                    continue
                if len(row) != 1:
                    content = _row_content(
                        row,
                        places_by_page[page_index],
                        body_size,
                        footnotes=footnotes,
                        emitted=emitted_footnotes,
                    )
                    blocks.append({"type": "paragraph", "content": content})
                    index += 1
                    continue
                item = row[0]
                level = heading_levels.get(round(item["size"], 1))
                if level is not None:
                    level = min(level, last_heading_level + 1)
                    last_heading_level = level
                    heading = {
                        "type": "heading",
                        "level": level,
                        "content": _content(item, styled=False),
                    }
                    page_number = pages[page_index] + 1
                    if page_number in target_pages and page_number not in anchored_pages:
                        heading["id"] = f"page-{page_number}"
                        anchored_pages.add(page_number)
                    blocks.append(heading)
                    index += 1
                    continue
                unordered_height = _unordered_list_height(rows, index, body_size, left_margin)
                if unordered_height:
                    blocks.append(
                        {
                            "type": "list",
                            "ordered": False,
                            "items": [
                                {
                                    "content": _content(
                                        rows[row_index][0],
                                        footnotes=footnotes,
                                        emitted=emitted_footnotes,
                                    )
                                }
                                for row_index in range(index, index + unordered_height)
                            ],
                        }
                    )
                    index += unordered_height
                    continue
                match = ordered.match(item["text"])
                if match and int(match.group(1)):
                    items = []
                    expected = int(match.group(1))
                    while index < len(rows) and len(rows[index]) == 1:
                        candidate = ordered.match(rows[index][0]["text"])
                        if candidate is None or int(candidate.group(1)) != expected:
                            break
                        items.append(_without_prefix(rows[index][0], candidate.start(2)))
                        expected += 1
                        index += 1
                    if len(items) >= 2:
                        blocks.append(
                            {
                                "type": "list",
                                "ordered": True,
                                "start": int(match.group(1)),
                                "items": [
                                    {
                                        "content": _content(
                                            entry, footnotes=footnotes, emitted=emitted_footnotes
                                        )
                                    }
                                    for entry in items
                                ],
                            }
                        )
                        continue
                    index -= len(items)
                if item["runs"] and all(run["monospace"] for run in item["runs"]):
                    lines = []
                    while index < len(rows) and len(rows[index]) == 1:
                        candidate = rows[index][0]
                        if not candidate["runs"] or not all(
                            run["monospace"] for run in candidate["runs"]
                        ):
                            break
                        lines.append(candidate.get("indent", "") + candidate["text"])
                        index += 1
                    text = "\n".join(lines)
                    block = {"type": "code_block", "text": text}
                    if language := _infer_code_language(text):
                        block["language"] = language
                    blocks.append(block)
                    continue
                while index + 1 < len(rows) and len(rows[index + 1]) == 1:
                    following = rows[index + 1][0]
                    gap = following["bbox"][1] - item["bbox"][3]
                    aligned = abs(following["bbox"][0] - item["bbox"][0]) <= body_size * 0.4
                    if (
                        gap > body_size * 0.7
                        or not aligned
                        or heading_levels.get(round(following["size"], 1)) is not None
                        or ordered.match(following["text"])
                        or (
                            following["runs"] and all(run["monospace"] for run in following["runs"])
                        )
                    ):
                        break
                    _join_lines(item, following)
                    index += 1
                is_quote = (
                    item["bbox"][0] - left_margin >= body_size * 0.75
                    and item["bbox"][0] - left_margin <= body_size * 3
                    and len(item["text"]) >= 40
                    and item["runs"]
                    and all(run["italic"] for run in item["runs"] if run["text"].strip())
                )
                blocks.append(
                    {
                        "type": "quote" if is_quote else "paragraph",
                        "content": _content(
                            item,
                            suppress_italic=is_quote,
                            footnotes=footnotes,
                            emitted=emitted_footnotes,
                        ),
                    }
                )
                index += 1
            for figure_index, region in enumerate(figure_regions[page_index]):
                if figure_index not in emitted_figures:
                    blocks.append(region["block"])
        emitted_definitions = {
            id(block) for label, block in held_definitions if label in emitted_footnotes
        }
        blocks = [block for block in blocks if id(block) not in emitted_definitions]
        _anchor_unheaded_target_pages(blocks, target_pages, anchored_pages, pages[0] + 1)
        unanchored_links = _drop_unanchored_links(
            blocks, {f"#page-{page}" for page in target_pages - anchored_pages}
        )
        block_pages = _block_pages(blocks, pages[0] + 1)
        merged_tables = _merge_continued_tables(blocks, block_pages)
        metadata = document.get_metadata_dict()
        result: dict[str, Any] = {"version": 1, "blocks": blocks}
        provenance = _inference_provenance(blocks, block_pages)
        if provenance:
            result["provenance"] = provenance
        diagnostics = []
        if repeated_furniture:
            diagnostics.append(
                f"suppressed {len(repeated_furniture)} repeated header/footer pattern(s)"
            )
        diagnostics.extend(
            f"page {page}: {count}-column reading order inferred from stable gutters"
            for page, count in sorted(column_pages.items())
        )
        if merged_tables:
            diagnostics.append(f"merged {merged_tables} table continuation(s) across page breaks")
        if dropped_internal_links:
            diagnostics.append(
                f"dropped {dropped_internal_links} internal link run(s) whose destination "
                "was outside the selected page range"
            )
        if unanchored_links:
            diagnostics.append(
                f"dropped {unanchored_links} internal link run(s) whose destination page has no "
                "heading, paragraph or figure to anchor"
            )
        if diagnostics:
            result["diagnostics"] = diagnostics
        if metadata.get("Title", "").strip():
            result["title"] = metadata["Title"].strip()
        if metadata.get("Author", "").strip():
            result["author"] = metadata["Author"].strip()
        return result
    finally:
        document.close()


def text_coverage(path: Path, start: int = 1, end: int | None = None) -> float:
    document = pdfium.PdfDocument(path)
    try:
        counts = []
        for number in _range(document, start, end):
            text_page = document[number].get_textpage()
            try:
                counts.append(len("".join(text_page.get_text_range().split())))
            finally:
                text_page.close()
        return sum(counts) / len(counts) if counts else 0.0
    finally:
        document.close()


def positioned_text(path: Path, start: int = 1, end: int | None = None) -> list[dict[str, Any]]:
    document = pdfium.PdfDocument(path)
    try:
        pages = list(_range(document, start, end))
        objects = _document_objects(document, pages)
        _drop_out_of_range_internal_links(objects, pages)
        result = []
        for number, page_objects in zip(pages, objects, strict=True):
            page = document[number]
            width, height = page.get_size()
            for item in page_objects:
                evidence = {
                    "page": number + 1,
                    "bbox": [round(float(value), 2) for value in item["bbox"]],
                    "page_size": [round(width, 2), round(height, 2)],
                    "text": item["text"],
                }
                urls = list(dict.fromkeys(run["url"] for run in item["runs"] if run.get("url")))
                if urls:
                    evidence["urls"] = urls
                result.append(evidence)
        return result
    finally:
        document.close()


def render_pages(
    path: Path, directory: Path, start: int, end: int | None, *, dpi: int, max_pages: int
) -> list[Path]:
    document = pdfium.PdfDocument(path)
    try:
        pages = list(_range(document, start, end))
        if len(pages) > max_pages:
            raise ValueError(f"selected range has {len(pages)} pages; maximum is {max_pages}")
        result = []
        for number in pages:
            target = directory / f"page-{number + 1}.png"
            bitmap = document[number].render(scale=dpi / 72, rev_byteorder=True)
            try:
                bitmap.to_pil().save(target)
            finally:
                bitmap.close()
            result.append(target)
        return result
    finally:
        document.close()


def extract_embedded_images(
    path: Path, output_dir: Path, start: int = 1, end: int | None = None
) -> list[Path]:
    """Extract unique raster page objects through PDFium's decoded bitmap API."""
    output_dir.mkdir(parents=True, exist_ok=True)
    document = pdfium.PdfDocument(path)
    seen: set[str] = set()
    result = []
    try:
        for page_number in _range(document, start, end):
            page = document[page_number]
            figure_number = 0
            for item in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,), max_depth=8):
                bitmap = item.get_bitmap(render=True, scale_to_original=True)
                try:
                    image = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
                digest = _image_digest(image)
                if digest in seen:
                    continue
                seen.add(digest)
                figure_number += 1
                target = output_dir / f"page-{page_number + 1}-figure-{figure_number}.png"
                image.save(target)
                result.append(target)
        return result
    finally:
        document.close()
