import json
from collections import Counter
from typing import Any

import pytest

from pdf_to_carve import reconcile
from pdf_to_carve.reconcile import reconcile_hybrid


def text(value: str) -> list[dict[str, str]]:
    return [{"type": "text", "text": value}]


def test_hybrid_rejects_wording_changes_and_accepts_code_whitespace_repairs() -> None:
    baseline = {
        "version": 1,
        "blocks": [
            {"type": "paragraph", "content": text("Exact source wording.")},
            {"type": "code_block", "text": "if (true) {\nreturn 1;\n}", "language": "php"},
        ],
    }
    visual = {
        "version": 1,
        "blocks": [
            {"type": "paragraph", "content": text("Changed source wording.")},
            {"type": "code_block", "text": "if (true) {\n    return 1;\n}", "language": "js"},
        ],
    }
    result = reconcile_hybrid(baseline, visual)
    assert result["blocks"][0] == baseline["blocks"][0]
    assert result["blocks"][1]["text"] == "if (true) {\n    return 1;\n}"
    assert result["blocks"][1]["language"] == "php"


def test_hybrid_accepts_exact_structural_upgrade_and_keeps_table_alignment() -> None:
    baseline = {
        "version": 1,
        "blocks": [
            {
                "type": "table",
                "headers": [text("Name"), text("Value")],
                "alignments": ["left", "right"],
                "rows": [[text("A"), text("1")]],
            }
        ],
    }
    visual = {
        "version": 1,
        "blocks": [
            {
                "type": "table",
                "headers": [text("Name"), text("Value")],
                "rows": [[text("A"), text("1")]],
            }
        ],
    }
    result = reconcile_hybrid(baseline, visual)
    assert result["blocks"][0]["alignments"] == ["left", "right"]


def test_hybrid_pdf_alignment_overrides_conflicting_visual_guess() -> None:
    baseline = {
        "version": 1,
        "blocks": [
            {
                "type": "table",
                "headers": [text("Name"), text("Value")],
                "alignments": ["left", "right"],
                "rows": [[text("A"), text("1")]],
            }
        ],
    }
    visual = {
        "version": 1,
        "blocks": [
            {
                "type": "table",
                "headers": [text("Name"), text("Value")],
                "alignments": ["center", "left"],
                "rows": [[text("A"), text("1")]],
            }
        ],
    }
    assert reconcile_hybrid(baseline, visual)["blocks"][0]["alignments"] == ["left", "right"]


def test_hybrid_requires_confident_geometry_for_semantic_diagram_upgrade() -> None:
    baseline = {"version": 1, "blocks": [{"type": "paragraph", "content": text("Plan Build Ship")}]}
    diagram = {"type": "code_block", "language": "mermaid", "text": "Plan --> Build --> Ship"}
    without_evidence = {"version": 1, "blocks": [diagram]}
    assert reconcile_hybrid(baseline, without_evidence)["blocks"] == baseline["blocks"]

    with_evidence = {
        "version": 1,
        "blocks": [diagram],
        "provenance": [{"block": 0, "page": 1, "bbox": [0, 0, 100, 40], "confidence": 0.9}],
    }
    assert reconcile_hybrid(baseline, with_evidence)["blocks"][0]["language"] == "mermaid"


def test_hybrid_remaps_and_combines_provenance_after_structural_repair() -> None:
    baseline = {
        "version": 1,
        "blocks": [
            {"type": "paragraph", "content": text("One")},
            {"type": "paragraph", "content": text("Two")},
            {"type": "paragraph", "content": text("After")},
        ],
        "provenance": [
            {"block": 0, "page": 1, "warnings": ["first evidence"]},
            {"block": 1, "page": 1},
            {"block": 2, "page": 2, "warnings": ["after evidence"]},
        ],
    }
    visual = {
        "version": 1,
        "blocks": [
            {
                "type": "list",
                "items": [{"content": text("One")}, {"content": text("Two")}],
            }
        ],
        "provenance": [{"block": 0, "page": 1, "bbox": [0, 0, 100, 40], "confidence": 0.95}],
    }
    result = reconcile_hybrid(baseline, visual)
    assert [block["type"] for block in result["blocks"]] == ["list", "paragraph"]
    assert [entry["block"] for entry in result["provenance"]] == [0, 1]
    assert result["provenance"][1]["page"] == 2
    assert "first evidence" in result["provenance"][0]["warnings"]


def _hybrid(baseline: list[dict[str, Any]], visual: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconcile one confident visual block against a baseline."""
    provenance = [{"block": 0, "page": 1, "bbox": [0, 0, 100, 40], "confidence": 0.9}]
    return reconcile_hybrid(
        {"version": 1, "blocks": baseline},
        {"version": 1, "blocks": [visual], "provenance": provenance},
    )["blocks"]


@pytest.mark.parametrize(
    "visual",
    [
        {"type": "code_block", "text": "Balance 10 + 900"},
        {"type": "code_block", "text": "Balance[Balance 10] --> 900", "language": "mermaid"},
        {"type": "code_block", "text": "A[Balance 10] --> B[Profit]", "language": "mermaid"},
        {"type": "figure", "src": "x.png", "alt": "", "caption": text("Balance 10 and 900")},
        {"type": "quote", "content": text("balance 10")},
    ],
)
def test_hybrid_rejects_content_the_pdf_does_not_state(visual: dict[str, Any]) -> None:
    baseline = [{"type": "paragraph", "content": text("Balance 10")}]
    assert _hybrid(baseline, visual) == baseline


def test_hybrid_accepts_a_diagram_of_several_labels() -> None:
    baseline = [
        {"type": "paragraph", "content": text(label)} for label in ("Intro", "Plan", "Build it")
    ]
    diagram = {
        "type": "code_block",
        "language": "mermaid",
        "text": "flowchart LR\n  A[Plan] --> B[Build it]",
    }
    assert _hybrid(baseline, diagram) == [baseline[0], diagram]


def test_hybrid_compares_code_case_sensitively() -> None:
    baseline = [{"type": "code_block", "text": "return userID"}]
    assert _hybrid(baseline, {"type": "code_block", "text": "return userid"}) == baseline


@pytest.mark.parametrize("alt", ["Original", ""])
def test_hybrid_keeps_an_extracted_figure(alt: str) -> None:
    baseline = [
        {"type": "figure", "src": "assets/real.png", "alt": alt},
        {"type": "paragraph", "content": text("Plan")},
    ]
    code = {"type": "code_block", "text": "Plan --> Plan", "language": "mermaid"}
    assert _hybrid(baseline, code)[0] == baseline[0]
    figure = {"type": "figure", "src": "guess.png", "alt": "A red square"}
    assert _hybrid(baseline, figure)[0] == {**figure, "src": "assets/real.png"}


def test_hybrid_keeps_a_page_break_beside_a_repair() -> None:
    baseline = [
        {"type": "paragraph", "content": text("Before")},
        {"type": "page_break"},
        {"type": "paragraph", "content": text("One")},
    ]
    quote = {"type": "quote", "content": text("One")}
    assert _hybrid(baseline, quote) == [*baseline[:2], quote]


def test_hybrid_work_grows_with_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    compact = reconcile._compact

    def counted(value: Any) -> str:
        nonlocal calls
        calls += 1
        return compact(value)

    monkeypatch.setattr(reconcile, "_compact", counted)
    blocks = [{"type": "paragraph", "content": text(f"Line {index}")} for index in range(100)]
    changed = [{"type": "paragraph", "content": text(f"Line {index}.")} for index in range(100)]
    result = reconcile_hybrid({"version": 1, "blocks": blocks}, {"version": 1, "blocks": changed})
    assert result["blocks"] == blocks
    assert calls <= 400


def _label_blocks(*labels: str | None) -> list[dict[str, Any]]:
    return [
        {"type": "paragraph", "content": [{"type": "text", "text": label}]}
        if label
        else {"type": "page_break"}
        for label in labels
    ]


def _reconcile_code(blocks: list[dict[str, Any]], language: str, text: str) -> list[dict[str, Any]]:
    visual = {
        "version": 1,
        "blocks": [{"type": "code_block", "language": language, "text": text}],
        "provenance": [{"block": 0, "page": 1, "bbox": [0, 0, 100, 40], "confidence": 0.9}],
    }
    return reconcile_hybrid({"version": 1, "blocks": blocks}, visual)["blocks"]


def test_diagram_takes_no_more_labels_than_it_shows() -> None:
    blocks = _label_blocks("Plan", "Plan", "Build")
    result = _reconcile_code(blocks, "mermaid", "graph LR\nA[Plan] --> B[Build]")
    assert result[0] == blocks[0]
    assert [block["type"] for block in result] == ["paragraph", "code_block"]


def test_diagram_does_not_cross_a_page_break() -> None:
    blocks = _label_blocks("Plan", None, "Build")
    assert _reconcile_code(blocks, "mermaid", "graph LR\nA[Plan] --> B[Build]") == blocks


def _chart(*values: float) -> str:
    dataset = {"label": "Sales", "data": values, "borderWidth": 3}
    title = {"plugins": {"title": {"display": True, "text": "By month"}}}
    data = {"labels": ["Jan", "Feb"], "datasets": [dataset]}
    return json.dumps({"type": "bar", "data": data, "options": title})


def test_chart_replaces_the_labels_and_values_it_shows() -> None:
    blocks = _label_blocks("By month", "Sales", "Jan 10 Feb 20.5")
    (block,) = _reconcile_code(blocks, "chart", _chart(10, 20.5))
    assert block["language"] == "chart"


def test_hidden_chart_title_stays_text() -> None:
    blocks = _label_blocks("By month", "Sales", "Jan 10 Feb 20.5")
    source = _chart(10, 20.5).replace('"display": true', '"display": false')
    result = _reconcile_code(blocks, "chart", source)
    assert result[0] == blocks[0]
    assert [block["type"] for block in result] == ["paragraph", "code_block"]


@pytest.mark.parametrize(
    ("text", "labels", "values"),
    [
        ("1 10 2 1", ["1", "2"], [1, 10]),
        ("Jan -.5 Feb 20.5", ["Jan", "Feb"], [5, 20.5]),
        ("Jan (10) Feb 20.5", ["Jan", "Feb"], [10, 20.5]),
        ("Jan -10 Feb 20", ["Jan", "Feb"], ["\N{MINUS SIGN}10", 20]),
        ("Jan \N{FULLWIDTH DIGIT ONE}", ["Jan"], ["\N{FULLWIDTH DIGIT ONE}"]),
        ("\N{VULGAR FRACTION ONE HALF} 1", ["\N{VULGAR FRACTION ONE HALF}"], [1]),
    ],
)
def test_chart_with_unclear_numbers_is_rejected(
    text: str, labels: list[str], values: list[Any]
) -> None:
    blocks = _label_blocks(text)
    data = {"labels": labels, "datasets": [{"data": values}]}
    source = json.dumps({"type": "bar", "data": data})
    assert _reconcile_code(blocks, "chart", source) == blocks


@pytest.mark.parametrize("text", ["Jan \N{MINUS SIGN}10 Feb 20.5", "Jan Feb -10 20.5"])
def test_chart_matches_the_usual_orders_and_minus_signs(text: str) -> None:
    (block,) = _reconcile_code(_label_blocks("By month", "Sales", text), "chart", _chart(-10, 20.5))
    assert block["language"] == "chart"


def test_chart_needs_every_repeated_value() -> None:
    blocks = _label_blocks("By month", "Sales", "Jan 10 Feb")
    assert _reconcile_code(blocks, "chart", _chart(10, 10)) == blocks


@pytest.mark.parametrize(
    "source",
    [
        _chart(10, 21.5),
        _chart(10, 20.5, 900),
        _chart(-10, 20.5),
        _chart(20.5, 10),
        _chart(10, 20.5).replace('"type": "bar", ', ""),
        "{",
        "[]",
        '{"type": "bar", "data": {"labels": ["Sales"], "datasets": {}}}',
        '{"type": "bar", "data": {"datasets": [{"label": "Sales", "data": {"Jan": 10}}]}}',
    ],
)
def test_chart_with_other_values_is_rejected(source: str) -> None:
    blocks = _label_blocks("By month", "Sales", "Jan 10 Feb 20.5")
    assert _reconcile_code(blocks, "chart", source) == blocks


def _series_chart(**series: list[Any]) -> str:
    datasets = [{"label": name, "data": values} for name, values in series.items()]
    title = {"plugins": {"title": {"display": True, "text": "By month"}}}
    data = {"labels": ["Jan", "Feb"], "datasets": datasets}
    return json.dumps({"type": "bar", "data": data, "options": title})


@pytest.mark.parametrize(
    "labels",
    [
        ("By month", "Sales Net costs", "Jan 10 5", "Feb 20.5 -8"),
        ("By month", "Jan 10 5", "Feb 20.5 -8", "Sales Net costs"),
        ("By month", "Jan Feb", "Sales 10 20.5", "Net costs 5 \N{MINUS SIGN}8"),
        ("Sales 10 20.5", "Net costs 5 -8", "Jan Feb", "By month"),
    ],
)
def test_chart_with_several_datasets_replaces_its_text(labels: tuple[str, ...]) -> None:
    source = _series_chart(**{"Sales": [10, 20.5], "Net costs": [5, -8]})
    (block,) = _reconcile_code(_label_blocks(*labels), "chart", source)
    assert block == {"type": "code_block", "language": "chart", "text": source}


@pytest.mark.parametrize(
    ("labels", "series"),
    [
        (("Sales Costs", "Jan 10 5 Feb 20 8"), {"Sales": [5, 8], "Costs": [10, 20]}),
        (("Sales Costs", "Jan 10 5 Feb 20 8"), {"Costs": [10, 20], "Sales": [5, 8]}),
        (("Sales Costs", "Jan 10 5 Feb 20 8"), {"Sales": [10, 20], "Costs": [5, 9]}),
        (("Sales Costs", "Jan 10 5 Feb 20 8"), {"Sales": [10, 20]}),
        (("Sales Costs", "Jan 10 5 Feb 20"), {"Sales": [10, 20], "Costs": [5]}),
        (("Jan Feb", "Sales 10 20 Costs 5 8"), {"Sales": [10, 5], "Costs": [20, 8]}),
        (("10 20", "5 8", "Jan Feb", "Sales Costs"), {"Sales": [10, 20], "Costs": [5, 8]}),
        (("Jan 10 5 Feb 20 8",), {"": [10, 20], " ": [5, 8]}),
        (("Jan Feb", "1 10 20 2 5 8"), {"1": [10, 20], "2": [5, 8]}),
        (("Jan Feb", "Sales 10 1 2", "Costs 5 3 4"), {"Sales 10": [1, 2], "Costs 5": [3, 4]}),
        (("Jan Feb", "Sales 9% 1 2", "Costs 3 4"), {"Sales 9%": [1, 2], "Costs": [3, 4]}),
        (
            ("Jan Feb", "Sales \N{VULGAR FRACTION ONE HALF} 1 2", "Costs 3 4"),
            {"Sales \N{VULGAR FRACTION ONE HALF}": [1, 2], "Costs": [3, 4]},
        ),
    ],
)
def test_chart_with_unclear_datasets_is_rejected(
    labels: tuple[str, ...], series: dict[str, list[Any]]
) -> None:
    blocks = _label_blocks("By month", *labels)
    assert _reconcile_code(blocks, "chart", _series_chart(**series)) == blocks


def test_a_label_cannot_hide_a_value() -> None:
    blocks = _label_blocks("Sales Costs", "Jan 10 5 Feb 20 8 1")
    datasets = [{"label": "Sales", "data": [10, 8]}, {"label": "Costs", "data": [5, 1]}]
    data = {"labels": ["Jan", "Feb 20"], "datasets": datasets}
    assert _reconcile_code(blocks, "chart", json.dumps({"type": "bar", "data": data})) == blocks


def test_chart_starts_come_in_order_and_on_demand() -> None:
    index = reconcile._Baseline(_label_blocks(*["x", "Jan", "y", "Jan", "z", "z", "z", "Jan"]), 2)
    assert list(index._chart_starts(Counter(["Jan"]), 0)) == [0, 1, 2, 3, 6, 7]
    assert list(index._chart_starts(Counter(["Jan"]), 3)) == [3, 6, 7]
    assert next(index._chart_starts(Counter(["Jan"]), 1)) == 1


@pytest.mark.parametrize("display", [{}, {"display": 0}])
def test_a_title_the_chart_does_not_show_stays_text(display: dict[str, int]) -> None:
    blocks = _label_blocks("Mar 30 9", "Sales Costs", "Jan 10 5 Feb 20 8")
    chart = json.loads(_series_chart(Sales=[10, 20], Costs=[5, 8]))
    chart["options"] = {"plugins": {"title": {"text": "Mar 30 9", **display}}}
    result = _reconcile_code(blocks, "chart", json.dumps(chart))
    assert result[0] == blocks[0]
    assert [block["type"] for block in result] == ["paragraph", "code_block"]


def test_a_dataset_name_that_is_no_text_is_rejected() -> None:
    blocks = _label_blocks("Sales", "Jan 10 Feb 20.5")
    assert (
        _reconcile_code(blocks, "chart", _chart(10, 20.5).replace('"Sales"', '["Sales"]')) == blocks
    )


def test_chart_without_datasets_is_rejected() -> None:
    blocks = _label_blocks("By month", "Jan Feb")
    assert _reconcile_code(blocks, "chart", _series_chart()) == blocks


def test_table_with_every_dataset_stays_a_table() -> None:
    headers = [text("Sales"), text("Costs")]
    rows = [[text("Jan"), text("10"), text("5")], [text("Feb"), text("20"), text("8")]]
    table = {"type": "table", "headers": [[], *headers], "rows": rows}
    blocks = [*_label_blocks("By month"), table]
    source = _series_chart(Sales=[10, 20], Costs=[5, 8])
    assert _reconcile_code(blocks, "chart", source) == blocks
