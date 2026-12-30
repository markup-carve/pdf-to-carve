"""Deterministic reconciliation between trusted PDF text and visual repair output."""

from __future__ import annotations

import copy
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from functools import cached_property
from typing import Any, NamedTuple

from .model import INLINE_TYPES

_TEXT_FIELDS = (
    "content",
    "children",
    "headers",
    "rows",
    "items",
    "title",
    "caption",
    "attribution",
)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_text(item) for item in value)
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("text"), str):
        return str(value.get("text", ""))
    return " ".join(_text(value[field]) for field in _TEXT_FIELDS if field in value)


def _compact(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value))


def _tokens(value: Any) -> Counter[str]:
    return Counter(re.findall(r"[\w$]+", _text(value)))


_DIAGRAM_LANGUAGES = {"mermaid", "dot", "graphviz", "plantuml", "d2"}
_DIAGRAM_WORDS = {
    "box",
    "bt",
    "class",
    "classdef",
    "digraph",
    "direction",
    "edge",
    "end",
    "enduml",
    "fill",
    "flowchart",
    "graph",
    "label",
    "lr",
    "node",
    "rankdir",
    "rl",
    "shape",
    "startuml",
    "strict",
    "stroke",
    "style",
    "subgraph",
    "tb",
    "td",
}


def _diagram_syntax(text: str) -> set[str]:
    """Return the words of a diagram that name its parts rather than state content."""
    identifiers = set(re.findall(r"\b(\w*[A-Za-z_]\w*)\s*[\[({]", text))
    return identifiers | {
        word for word in re.findall(r"\w+", text) if word.casefold() in _DIAGRAM_WORDS
    }


def _chart_words(value: Any) -> list[str]:
    """Return the words in order; splitting at spaces only keeps signs and units."""
    return _text(value).replace("\N{MINUS SIGN}", "-").split()


# Marks in the text of inline nodes. `str.split` and `str.strip` take the first two as spaces.
_APART = "\x1f"
_UNCLEAR = "\x1e"
_SCRIPT = "\x01"


def _marked_text(nodes: list[Any]) -> str:
    """Return the text of inline nodes; nodes without a space between them share a word."""
    parts = []
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            parts.append(_text(node))
            continue
        kind = node.get("type")
        text = node.get("text")
        if not isinstance(text, str):
            text = _marked_text(node.get("children", []))
            if kind == "footnote":
                text = f" {text} "
            elif kind in {"superscript", "subscript"}:
                text = _SCRIPT + text + _SCRIPT
        elif not text.strip():
            # An empty text node beside the space marks a column gap. Without the space it
            # marks a gap that holds other text.
            beside = nodes[max(index - 1, 0) : index] + nodes[index + 1 : index + 2]
            texts = [
                str(item.get("text", ""))
                for item in beside
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            if text:
                text = _APART if texts else _UNCLEAR
            else:
                text = "" if any(map(str.isspace, texts)) else _UNCLEAR
        else:  # The page can hold the mark too, as a glyph without a character.
            text = text.replace(_SCRIPT, "\N{REPLACEMENT CHARACTER}")
        parts.append(text)
    return "".join(parts)


def _chart_titles(value: Any) -> list[str]:
    """Return the visible `text` options of a chart, such as its title."""
    if isinstance(value, list):
        return [text for item in value for text in _chart_titles(item)]
    if not isinstance(value, dict) or value.get("display") is False:
        return []
    # A title of Chart.js is hidden unless `display` says otherwise. Numbers are strings here.
    texts = value.get("text", []) if value.get("display") is True else []
    texts = texts if isinstance(texts, list) else [texts]
    # The items of a list are the lines of one title.
    title = " ".join(text for text in texts if isinstance(text, str))
    return [title] * bool(title) + [
        text for key, item in value.items() if key != "text" for text in _chart_titles(item)
    ]


class _Cell(NamedTuple):
    """The words of a piece of text; not `clear` if it may be several pieces."""

    words: list[str]
    clear: bool


def _chart_cells(value: Any) -> list[_Cell]:
    """Return the words of a block, grouped by the pieces of text the page sets apart.

    A table cell and a list item are such pieces. So are the parts of a line that
    the extraction separates with a text node of only spaces. Between two styled
    nodes such a text can also be an ordinary space, which leaves the piece unclear
    unless the extraction marked a column gap with an empty text node.
    """
    if isinstance(value, dict) and not isinstance(value.get("text"), str):
        return [
            cell for field in _TEXT_FIELDS if field in value for cell in _chart_cells(value[field])
        ]
    if not isinstance(value, list):
        cells = [_Cell(_chart_words(value), True)]
    elif any(isinstance(item, dict) and item.get("type") in INLINE_TYPES for item in value):
        # A raised or lowered digit is not a further digit of the number beside it.
        marked = re.sub(rf"(?<=\d){_SCRIPT}+(?=\d)", "^", _marked_text(value))
        cells = [
            _Cell(_chart_words(piece), _UNCLEAR not in piece.strip())
            for piece in marked.replace(_SCRIPT, "").split(_APART)
        ]
    else:
        cells = [cell for item in value for cell in _chart_cells(item)]
    return [cell for cell in cells if cell.words]


class _Part(NamedTuple):
    """A label, name or value of a chart; `alone` if it must fill a piece of the page."""

    words: list[str]
    alone: bool


class _Chart(NamedTuple):
    """What the text of a page must state to become a chart."""

    words: Counter[str]
    orders: list[list[_Part]]
    apart: list[list[str]]  # numbered texts outside the orders, such as a title
    several: bool


def _chart_parts(texts: list[str]) -> list[_Part]:
    """Return the labels or names; one with a bare number needs all of them set apart."""
    numbered = any(map(_has_bare_number, texts))
    return [_Part(_chart_words(text), numbered) for text in texts]


def _chart_orders(
    labels: list[_Part], names: list[_Part], series: list[list[_Part]]
) -> list[list[_Part]]:
    """Return the orders of the data that tell which number belongs where."""
    rows = [part for row in zip(labels, *series, strict=True) for part in row]
    if len(series) == 1:
        return [rows, [*labels, *series[0]], [*series[0], *labels]]
    named = [part for name, data in zip(names, series, strict=True) for part in (name, *data)]
    orders = [[*names, *rows], [*rows, *names], [*labels, *named], [*named, *labels]]
    if all(_has_bare_number(" ".join(name.words)) for name in names):
        # The extraction joins the lines of a stacked legend to one text.
        legend = _Part([word for name in names for word in name.words], True)
        orders += [[legend, *rows], [*rows, legend]]
    return orders


def _has_letter(text: str) -> bool:
    return any(map(str.isalpha, text))


def _has_bare_number(text: str) -> bool:
    """Whether a word of the text could be a value of the page."""
    return any(any(map(str.isnumeric, word)) and not _has_letter(word) for word in text.split())


def _chart_evidence(source: str) -> _Chart | None:
    """Return what the page must state for a Chart.js document to replace its text.

    Only flat datasets with labels that contain a letter are supported. The names of
    several datasets need a letter too. In other charts the text of the page does not
    tell which number belongs where.
    """
    try:
        chart = json.loads(source, parse_float=str, parse_int=str)
        labels, datasets = chart["data"]["labels"], chart["data"]["datasets"]
        series = [dataset["data"] for dataset in datasets]
        names = [dataset.get("label") or "" for dataset in datasets]
        titles = _chart_titles(chart.get("options"))
        flat = all(
            isinstance(items, list) and all(isinstance(item, str) for item in items)
            for items in (labels, *series)
        )
        if not flat or not series or any(len(labels) != len(values) for values in series):
            return None
        if not isinstance(chart["type"], str) or not all(isinstance(name, str) for name in names):
            return None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    several = len(series) > 1
    values = [value for data in series for value in data]
    if not all(re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", value) for value in values):
        return None
    outside = [
        text for text in (titles if several else [*names, *titles]) if _has_bare_number(text)
    ]
    if not labels or not all(map(_has_letter, [*labels, *(names if several else [])])):
        return None
    data = [[_Part([value], False) for value in values] for values in series]
    return _Chart(
        Counter(_chart_words([*labels, *values, *names, *titles])),
        _chart_orders(_chart_parts(labels), _chart_parts(names), data),
        [_chart_words(text) for text in outside],
        several,
    )


def _positions(whole: list[str], order: list[_Part]) -> Iterator[int]:
    """Yield where the words of an order stand in the text."""
    words = [word for part in order for word in part.words]
    for start in range(len(whole) - len(words) + 1):
        if whole[start : start + len(words)] == words:
            yield start


def _states(cells: list[_Cell], order: list[_Part], apart: list[list[str]]) -> bool:
    """Whether the text states an order, with numbered texts set apart from the values."""
    cell_at = {}
    places: dict[tuple[str, ...], list[int]] = {}
    found: list[str] = []
    for cell in cells:
        if cell.clear:
            cell_at[len(found)] = cell.words
            places.setdefault(tuple(cell.words), []).append(len(found))
        found += cell.words
    alone = []
    size = 0
    for part in order:
        if part.alone and part.words:
            alone.append((size, part.words))
        size += len(part.words)
    needed = [
        (places.get(words, []), len(words), count)
        for words, count in Counter(map(tuple, apart)).items()
    ]
    if any(len(starts) < count for starts, _, count in needed):
        return False
    return any(
        all(cell_at.get(start + offset) == words for offset, words in alone)
        and all(
            bisect_right(starts, start - length) + len(starts) - bisect_left(starts, start + size)
            >= count
            for starts, length, count in needed
        )
        for start in _positions(found, order)
    )


def _provenance_by_block(document: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {
        entry["block"]: entry
        for entry in document.get("provenance", [])
        if isinstance(entry, dict) and isinstance(entry.get("block"), int)
    }


def _confidence_backed(index: int, provenance: dict[int, dict[str, Any]]) -> bool:
    entry = provenance.get(index, {})
    return (
        isinstance(entry.get("bbox"), list)
        and len(entry["bbox"]) == 4
        and isinstance(entry.get("confidence"), (int, float))
        and entry["confidence"] >= 0.8
    )


def _repair(
    baseline: list[dict[str, Any]], visual: dict[str, Any], exact: bool
) -> dict[str, Any] | None:
    candidate = copy.deepcopy(visual)
    if any(block["type"] == "figure" for block in baseline) and (
        len(baseline) > 1 or candidate.get("type") != "figure"
    ):
        # Its image is evidence that no text comparison covers.
        return None
    if len(baseline) == 1 and baseline[0]["type"] == candidate.get("type") == "code_block":
        if not exact:
            return None
        if baseline[0].get("language"):
            candidate["language"] = baseline[0]["language"]
        return candidate
    if not exact:
        return candidate
    if len(baseline) == 1 and baseline[0]["type"] == candidate.get("type"):
        if candidate["type"] == "table" and baseline[0].get("alignments"):
            candidate["alignments"] = baseline[0]["alignments"]
            return candidate
        if candidate["type"] == "figure":
            candidate["src"] = baseline[0]["src"]
            return candidate
        return baseline[0]
    if candidate.get("type") in {"table", "list", "quote", "figure", "code_block"}:
        return candidate
    return None


class _Baseline:
    """Find the consecutive baseline blocks that state what a visual block states."""

    def __init__(self, blocks: list[dict[str, Any]], max_span: int):
        self.blocks = blocks
        self.max_span = max_span
        self.tokens = [_tokens(block) for block in blocks]
        parts = [_compact(block) for block in blocks]
        self.text = "".join(parts)
        self.offsets = [0]
        for part in parts:
            self.offsets.append(self.offsets[-1] + len(part))
        self.groups: dict[tuple[int, str, str], list[tuple[int, int]]] = {}
        for start, part in enumerate(parts):
            for end in range(start + 1, min(len(blocks), start + max_span) + 1):
                # A textless edge block belongs to no group; a lone figure is its own.
                if part and parts[end - 1]:
                    key = self._key(self.text, self.offsets[start], self.offsets[end])
                    self.groups.setdefault(key, []).append((start, end))
        self.figures = [
            (index, index + 1)
            for index, block in enumerate(blocks)
            if block["type"] == "figure" and not parts[index]
        ]

    @cached_property
    def chart_cells(self) -> list[list[_Cell]]:
        return [_chart_cells(block) for block in self.blocks]

    @cached_property
    def chart_words(self) -> list[list[str]]:
        return [[word for cell in cells for word in cell.words] for cells in self.chart_cells]

    @cached_property
    def chart_blocks(self) -> dict[str, list[int]]:
        """Map each word to the blocks that hold it."""
        blocks: dict[str, list[int]] = {}
        for index, words in enumerate(self.chart_words):
            for word in set(words):
                blocks.setdefault(word, []).append(index)
        return blocks

    def _chart_starts(self, wanted: Counter[str], cursor: int) -> Iterator[int]:
        """Yield the blocks from which a match can reach the rarest wanted word."""
        rarest = min((self.chart_blocks.get(word, []) for word in wanted), key=len)
        for position in range(bisect_left(rarest, cursor), len(rarest)):
            index = rarest[position]
            yield from range(max(cursor, index - self.max_span + 1), index + 1)
            cursor = index + 1

    @staticmethod
    def _key(text: str, start: int, end: int) -> tuple[int, str, str]:
        return end - start, text[start : min(start + 24, end)], text[max(start, end - 24) : end]

    def exact(self, candidate: dict[str, Any], cursor: int) -> tuple[int, int, Any] | None:
        text = _compact(candidate)
        groups = self.groups.get(self._key(text, 0, len(text)), []) if text else self.figures
        for index in range(bisect_left(groups, (cursor, 0)), len(groups)):
            start, end = groups[index]
            if text and not self.text.startswith(text, self.offsets[start]):
                continue
            repair = _repair(self.blocks[start:end], candidate, True)
            if repair is not None:
                return start, end, repair
        return None

    def diagram(self, candidate: dict[str, Any], cursor: int) -> tuple[int, int, Any] | None:
        """Match labels that a diagram connects; it may add syntax, never content."""
        wanted = _tokens(candidate)
        syntax = _diagram_syntax(_text(candidate))
        for start in range(cursor, len(self.blocks)):
            found: Counter[str] = Counter()
            for end in range(start + 1, min(len(self.blocks), start + self.max_span) + 1):
                found += self.tokens[end - 1]
                # A block without words, such as a page break, ends the search.
                if not self.tokens[end - 1] or not found <= wanted:
                    break
                if set(wanted) - set(found) <= syntax:
                    repair = _repair(self.blocks[start:end], candidate, False)
                    if repair is not None:
                        return start, end, repair
        return None

    def chart(self, candidate: dict[str, Any], cursor: int) -> tuple[int, int, Any] | None:
        """Match a chart whose data the text states in one of the usual orders."""
        evidence = _chart_evidence(_text(candidate))
        if evidence is None:
            return None
        wanted, orders, apart, several = evidence
        for start in self._chart_starts(wanted, cursor):
            found: list[str] = []
            for end in range(start + 1, min(len(self.blocks), start + self.max_span) + 1):
                tokens = self.chart_words[end - 1]
                found += tokens
                if not tokens or not Counter(found) <= wanted:
                    break
                # A table that already relates every number to its series stays.
                if (
                    several
                    and self.blocks[end - 1]["type"] == "table"
                    and any(any(True for _ in _positions(tokens, order)) for order in orders)
                ):
                    break
                if len(found) == wanted.total():
                    cells = [cell for block in self.chart_cells[start:end] for cell in block]
                    if any(_states(cells, order, apart) for order in orders):
                        repair = _repair(self.blocks[start:end], candidate, False)
                        if repair is not None:
                            return start, end, repair
                    break
        return None


def reconcile_hybrid(
    baseline: dict[str, Any], visual: dict[str, Any], *, max_baseline_span: int = 12
) -> dict[str, Any]:
    """Apply evidence-preserving visual repairs to deterministic text extraction."""
    base_blocks = baseline.get("blocks", [])
    visual_blocks = visual.get("blocks", [])
    provenance = _provenance_by_block(visual)
    mappings: list[tuple[int, int, dict[str, Any], int]] = []
    cursor = 0
    index = _Baseline(base_blocks, max_baseline_span)
    for visual_index, candidate in enumerate(visual_blocks):
        if not _compact(candidate) and candidate.get("type") != "figure":
            continue
        match = index.exact(candidate, cursor)
        if (
            match is None
            and candidate.get("type") == "code_block"
            and _confidence_backed(visual_index, provenance)
        ):
            language = str(candidate.get("language", "")).casefold()
            if language == "chart":
                match = index.chart(candidate, cursor)
            elif language in _DIAGRAM_LANGUAGES:
                match = index.diagram(candidate, cursor)
        if match:
            mappings.append((*match, visual_index))
            cursor = match[1]

    blocks = []
    remapped_provenance = []
    baseline_provenance = _provenance_by_block(baseline)
    cursor = 0

    def append_baseline(start: int, end: int) -> None:
        for baseline_index in range(start, end):
            output_index = len(blocks)
            blocks.append(copy.deepcopy(base_blocks[baseline_index]))
            if entry := baseline_provenance.get(baseline_index):
                remapped_provenance.append({**copy.deepcopy(entry), "block": output_index})

    for start, end, repair, visual_index in mappings:
        append_baseline(cursor, start)
        output_index = len(blocks)
        blocks.append(repair)
        entry = copy.deepcopy(provenance.get(visual_index, {}))
        inherited_warnings = [
            warning
            for baseline_index in range(start, end)
            for warning in baseline_provenance.get(baseline_index, {}).get("warnings", [])
        ]
        warnings = list(dict.fromkeys([*inherited_warnings, *entry.get("warnings", [])]))
        warnings.append("hybrid visual repair accepted after deterministic evidence check")
        entry.update(
            {
                "block": output_index,
                "page": entry.get("page", baseline_provenance.get(start, {}).get("page", 1)),
                "warnings": warnings,
            }
        )
        remapped_provenance.append(entry)
        cursor = end
    append_baseline(cursor, len(base_blocks))
    result = {
        key: copy.deepcopy(value)
        for key, value in baseline.items()
        if key not in {"blocks", "provenance", "diagnostics"}
    }
    result["version"] = 1
    result["blocks"] = blocks
    if remapped_provenance:
        result["provenance"] = remapped_provenance
    diagnostics = list(baseline.get("diagnostics", []))
    rejected = len(visual_blocks) - len(mappings)
    if rejected:
        diagnostics.append(
            f"hybrid rejected {rejected} visual block(s) that lacked matching text evidence"
        )
    if mappings:
        diagnostics.append(f"hybrid accepted {len(mappings)} evidence-preserving repair(s)")
    if diagnostics:
        result["diagnostics"] = diagnostics
    return result
