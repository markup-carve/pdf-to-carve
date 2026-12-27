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


_DIAGRAM_LANGUAGES = {"chart", "mermaid", "dot", "graphviz", "plantuml", "d2"}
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


def _leaves(value: Any) -> list[str]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item)]
    return [value] if isinstance(value, str) else []


def _chart_texts(value: Any) -> list[str]:
    """Return the strings of all `text` options, such as titles."""
    if isinstance(value, list):
        return [text for item in value for text in _chart_texts(item)]
    if not isinstance(value, dict):
        return []
    return [
        text
        for key, item in value.items()
        for text in (_leaves(item) if key == "text" else _chart_texts(item))
    ]


def _chart_content(source: str) -> Counter[str]:
    """Return the words and numbers a Chart.js document shows, without its configuration."""
    try:
        chart = json.loads(source, parse_float=str, parse_int=str)
        data = chart["data"]
        shown = _leaves(data.get("labels")) + _chart_texts(chart.get("options"))
        for dataset in data["datasets"]:
            shown += _leaves(dataset.get("label")) + _leaves(dataset.get("data"))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return Counter()
    return _tokens(shown)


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
        """Match labels that a diagram or chart shows; it may add syntax, never content."""
        source = _text(candidate)
        if str(candidate.get("language", "")).casefold() == "chart":
            wanted, syntax = _chart_content(source), set()
        else:
            wanted, syntax = _tokens(candidate), _diagram_syntax(source)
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
            and str(candidate.get("language", "")).casefold() in _DIAGRAM_LANGUAGES
            and _confidence_backed(visual_index, provenance)
        ):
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
