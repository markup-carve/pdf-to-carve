"""Indented literal text must not open a Carve block."""

import carve
import pytest

from pdf_to_carve.model import Document
from pdf_to_carve.serialize import to_carve

MARKERS = (
    "::: note important",
    ":::",
    "- item",
    "+",
    "> q",
    ": def",
    "| a |",
    "--- x",
    "= H",
    "1. x",
)


@pytest.mark.parametrize("indent", (" ", "   ", "\t", " \t"))
@pytest.mark.parametrize("marker", MARKERS)
@pytest.mark.parametrize("kind", ("paragraph", "list", "quote"))
def test_indented_marker_text_stays_text(kind: str, marker: str, indent: str) -> None:
    content = [{"type": "text", "text": f"{indent}{marker} tail"}]
    block = {
        "paragraph": {"type": "paragraph", "content": content},
        "list": {"type": "list", "ordered": False, "items": [{"content": content}]},
        "quote": {"type": "quote", "content": content},
    }[kind]
    source = to_carve(Document.from_json({"version": 1, "blocks": [block]}))
    errors = [d for d in carve.lint(source)["diagnostics"] if d["severity"] == "error"]
    assert errors == []
    assert f"{marker} tail" in carve.to_plain_text(source)


def test_a_leading_space_admonition_line_keeps_its_words() -> None:
    block = {"type": "paragraph", "content": [{"type": "text", "text": " ::: note important"}]}
    source = to_carve(Document.from_json({"version": 1, "blocks": [block]}))
    assert source == " \\::: note important\n"
