"""Text the extraction states must not turn into markup, and markup must not become text."""

from typing import Any

import carve
import pytest

from pdf_to_carve.model import Document
from pdf_to_carve.pipeline import convert_document
from pdf_to_carve.serialize import to_carve

Node = dict[str, Any]


def _text(value: str) -> Node:
    return {"type": "text", "text": value}


def _write(block: Node) -> str:
    return to_carve(Document.from_json({"version": 1, "blocks": [block]}))


def _html(*content: Node) -> str:
    return carve.to_html(_write({"type": "paragraph", "content": list(content)})).strip()


def _code_value(source: str) -> str:
    return carve.parse(source)["tree"]["children"][0]["value"]


@pytest.mark.parametrize(
    "value",
    [
        "[Status]: pending",
        "carve --version ...",
        "---yaml",
        "a ---- b .... c",
        "5 +-1 != 6",
        "![](x)",
        "[a][]",
        ":kbd[x]",
        "^[a",
        ". x",
        "Contact @support about (tm).",
        "(@a.b) _@c @@d \\@e",
        "user@example.com @3 é@f",
        "((tm)) (TM) (c)",
    ],
)
def test_literal_paragraph_keeps_its_characters(value: str) -> None:
    assert _html(_text(value)) == f"<p>{value}</p>"


def test_literal_task_marker_in_a_plain_list_item() -> None:
    items = [{"content": [_text("[x] Position")]}, {"content": [_text("[xy] Other")]}]
    assert _write({"type": "list", "items": items}) == "- \\[x] Position\n- [xy] Other\n"


def test_a_task_item_keeps_its_marker_bare() -> None:
    items = [{"checked": True, "content": [_text("done")]}]
    assert _write({"type": "list", "items": items}) == "- [x] done\n"


@pytest.mark.parametrize("label", ["a]b", "a[b", "[x](y)", "^a", "a\\"])
def test_brackets_stay_inside_a_link_label(label: str) -> None:
    link = {"type": "link", "url": "u", "children": [_text(label)]}
    assert _html(link) == f'<p><a href="u">{label}</a></p>'


def test_brackets_stay_inside_a_footnote() -> None:
    html = _html(_text("x"), {"type": "footnote", "children": [_text("a]b")]})
    assert "<p>a]b<a " in html


@pytest.mark.parametrize("before", ["!", "^", "[x]", ":kbd"])
def test_text_does_not_join_the_link_after_it(before: str) -> None:
    link = {"type": "link", "url": "here", "children": [_text("text")]}
    assert _html(_text(before), link) == f'<p>{before}<a href="here">text</a></p>'


@pytest.mark.parametrize("before", ["$", "!"])
def test_text_does_not_join_the_code_after_it(before: str) -> None:
    code = {"type": "code", "text": "x"}
    assert _html(_text(before), code) == f"<p>{before}<code>x</code></p>"


@pytest.mark.parametrize("value", ["`edge", "edge`", "`", "a``b", " a "])
def test_code_span_keeps_its_value(value: str) -> None:
    assert _html(_text("x"), {"type": "code", "text": value}) == f"<p>x<code>{value}</code></p>"


def test_touching_code_spans_become_one() -> None:
    assert _html({"type": "code", "text": "a"}, {"type": "code", "text": "b"}) == (
        "<p><code>ab</code></p>"
    )


@pytest.mark.parametrize("value", ["", "\n", "a\n", "a\n\n", "\na\n"])
def test_code_block_keeps_its_lines(value: str) -> None:
    assert _code_value(_write({"type": "code_block", "text": value})) == value


def test_literal_caret_cell_is_no_row_merge() -> None:
    table = {"type": "table", "headers": [[_text("H")]], "rows": [[[_text("X")]], [[_text("^")]]]}
    assert _write(table) == "|= H |\n| X |\n| \\^ |\n"


def test_mark_beside_a_word_is_forced_in_a_cell() -> None:
    cell = [_text("foo"), {"type": "strong", "children": [_text("bar")]}]
    table = {"type": "table", "headers": [[_text("H")]], "rows": [[cell]]}
    assert "foo<strong>bar</strong>" in carve.to_html(_write(table))


def test_cell_merging_both_ways_keeps_its_columns_and_says_so() -> None:
    both = {"content": [_text("X")], "rowspan": 2, "colspan": 2}
    down = {"content": [_text("Y")], "rowspan": 2}
    table = {
        "type": "table",
        "headers": [[_text(name)] for name in "ABC"],
        "rows": [[both, down], []],
    }
    result = convert_document(Document.from_json({"version": 1, "blocks": [table]}))
    assert result.source == "|= A |= B |= C |\n| X | < | Y |\n|  |  | ^ |\n"
    message = "row 1 merges 2 columns and 2 rows; only the column merge is kept"
    assert result.warnings == (f"block 0: {message}",)
    assert [item.code for item in result.report.diagnostics] == ["table-row-merge-lost"]


@pytest.mark.parametrize("title", ['Say "hi" \\ now', "a %% b", "[x](y) @me (tm)", "*a* {b}"])
def test_an_admonition_title_stands_on_its_opener(title: str) -> None:
    title_nodes = [_text(title)]
    source = _write(
        {"type": "admonition", "kind": "note", "title": title_nodes, "content": [_text("Due.")]}
    )
    assert source.startswith('::: note "')
    tree = carve.parse(source)["tree"]["children"][0]
    assert "".join(node["value"] for node in tree["title"]) == title
    assert 'aria-labelledby="adm-1"' in carve.to_html(source)


def test_an_admonition_title_with_a_quote_in_code_stays_in_the_body() -> None:
    title = [{"type": "code", "text": 'a"b'}]
    block = {"type": "admonition", "kind": "note", "title": title, "content": [_text("Due.")]}
    assert _write(block) == '::: note\n*`a"b`*\n\nDue.\n:::\n'


def test_an_empty_admonition_title_is_left_out() -> None:
    block = {"type": "admonition", "kind": "note", "title": [], "content": [_text("Due.")]}
    assert _write(block) == "::: note\nDue.\n:::\n"
