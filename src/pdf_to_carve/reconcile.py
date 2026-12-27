"""Deterministic reconciliation between trusted PDF text and visual repair output."""

from __future__ import annotations

import copy
import json
import re
from bisect import bisect_left
from collections import Counter
from typing import Any


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_text(item) for item in value)
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("text"), str):
        return str(value.get("text", ""))
    fields = (
        "content",
        "children",
        "headers",
        "rows",
        "items",
        "title",
        "caption",
        "attribution",
    )
    return " ".join(_text(value[field]) for field in fields if field in value)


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


def _chart_titles(value: Any) -> list[str]:
    """Return the visible `text` options of a chart, such as its title."""
    if isinstance(value, list):
        return [text for item in value for text in _chart_titles(item)]
    if not isinstance(value, dict) or value.get("display") is False:
        return []
    texts = value.get("text", [])
    texts = texts if isinstance(texts, list) else [texts]
    return [text for text in texts if isinstance(text, str)] + [
        text for key, item in value.items() if key != "text" for text in _chart_titles(item)
    ]


def _chart_evidence(source: str) -> tuple[Counter[str], list[list[str]]] | None:
    """Return the words a Chart.js document shows and the orders its data may stand in.

    Only one flat dataset with labels that contain a letter is supported. In
    other charts the text of the page does not tell which number belongs where.
    """
    try:
        chart = json.loads(source, parse_float=str, parse_int=str)
        labels, (dataset,) = chart["data"]["labels"], chart["data"]["datasets"]
        values, name = dataset["data"], dataset.get("label", "")
        titles = _chart_titles(chart.get("options"))
        flat = all(
            isinstance(items, list) and all(isinstance(item, str) for item in items)
            for items in (labels, values)
        )
        if not flat or len(labels) != len(values) or not isinstance(chart["type"], str):
            return None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    if not all(re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", value) for value in values):
        return None
    if not labels or not all(any(char.isalpha() for char in label) for label in labels):
        return None
    rows = _chart_words([part for pair in zip(labels, values, strict=True) for part in pair])
    orders = [rows, _chart_words([*labels, *values]), _chart_words([*values, *labels])]
    return Counter([*rows, *_chart_words([name, *titles])]), orders


def _contains(whole: list[str], part: list[str]) -> bool:
    return any(whole[i : i + len(part)] == part for i in range(len(whole) - len(part) + 1))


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
        wanted, orders = evidence
        for start in range(cursor, len(self.blocks)):
            found: list[str] = []
            for end in range(start + 1, min(len(self.blocks), start + self.max_span) + 1):
                tokens = _chart_words(self.blocks[end - 1])
                found += tokens
                if not tokens or not Counter(found) <= wanted:
                    break
                if len(found) == wanted.total():
                    if any(_contains(found, order) for order in orders):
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
