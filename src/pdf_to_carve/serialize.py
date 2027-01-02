"""Deterministic writer from the extraction model to conservative Carve."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from .model import HUMAN_CORRECTED_WARNING, Block, Document, Inline

_PUNCTUATION = re.compile(r"[\\/*~{}<>`#\[]")
_LINK = re.compile(r"\[[^\]\n]*\]\([^\n)]*\)")
_REFERENCE = re.compile(r"\[[^\]\n]+\]\[[^\]\n]*\]")
_INLINE_NOTE = re.compile(r"\^\[")
_NOTE_REFERENCE = re.compile(r"\[\^")
_EXTENSION = re.compile(r":(?=[A-Za-z][\w-]*\[)")
# A run of dashes, an ellipsis, `+-` or `!=` is a typographic sign unless escaped.
_SMART_RUN = re.compile(r"-(?=-)|(?<=-)-|\.(?=\.\.)|\+(?=-)|!(?==)")
# A mention opens only behind a character that is no letter or digit.
_MENTION = re.compile(r"(?<![^\W_])@(?=[0-9_.-]*[A-Za-z])")
_JOINS = {
    "link": re.compile(r"(?:[!^\]]|:[A-Za-z][\w-]*)$"),
    "code": re.compile(r"[$!]$"),
    "footnote": re.compile(r"\[$"),
}
_LINK_DEFINITION = re.compile(r"^\[(?:\\.|[^\]\\])*\]:")
_TASK_MARKER = re.compile(r"^\[[ xX_/!>?-]\](?= |$)")
_BLOCK_START = re.compile(r"^(?:[-+>:.] |:: |\||:::)")
_ORDERED_BLOCK_START = re.compile(r"^([A-Za-z0-9]+)([.)]) ")
_URL_SAFE = "/:#?&=@[]!$'*+,;%-._~"


def _escape(text: str, *, bracketed: bool = False) -> str:
    # In 0.2, bare `_` and `=` are text. Brackets need protection only when
    # they form complete link, reference, or footnote syntax. Record positions
    # first so an overlapping footnote/link opener is escaped only once.
    text = text.replace("\r", "").replace("\n", " ")
    brackets = {match.start() for match in _LINK.finditer(text)}
    for match in _REFERENCE.finditer(text):
        brackets.add(match.start())
        brackets.add(text.index("[", match.start() + 1, match.end()))
    brackets.update(match.start() + 1 for match in _INLINE_NOTE.finditer(text))
    brackets.update(match.start() for match in _NOTE_REFERENCE.finditer(text))
    escaped = _PUNCTUATION.sub(
        lambda match: (
            match.group()
            if match.group() == "[" and match.start() not in brackets
            else "\\" + match.group()
        ),
        text,
    )
    if bracketed:
        # A link label or a note ends at the first loose bracket in its text.
        escaped = re.sub(r"(\\.)|[\[\]]", lambda m: m.group(1) or "\\" + m.group(), escaped)
        if escaped.startswith("^"):
            escaped = "\\" + escaped
    escaped = _SMART_RUN.sub(r"\\\g<0>", _EXTENSION.sub(r"\\:", escaped))
    escaped = _MENTION.sub(r"\\@", escaped).replace("(tm)", r"\(tm)")
    return escaped.replace("%%", r"\%%")


def _escape_before(text: str, following: Inline | None) -> str:
    """Escape a final character the next node's opener would otherwise join."""
    match = _JOINS[following.type].search(text) if following and following.type in _JOINS else None
    if match is None:
        return text
    before = text[: match.start()]
    if (len(before) - len(before.rstrip("\\"))) % 2:
        return text
    return f"{before}\\{match.group()}"


def _merge_text_nodes(nodes: tuple[Inline, ...]) -> tuple[Inline, ...]:
    merged: list[Inline] = []
    for node in nodes:
        if (
            node.type == "text"
            and merged
            and merged[-1].type == "text"
            and not (merged[-1].text.endswith("%") and node.text.startswith("%"))
        ):
            merged[-1] = Inline("text", text=merged[-1].text + node.text)
        elif node.type == "code" and merged and merged[-1].type == "code":
            # Touching code spans read as one span with backticks inside.
            merged[-1] = Inline("code", text=merged[-1].text + node.text)
        else:
            merged.append(node)
    return tuple(merged)


def _escape_alt(text: str) -> str:
    return (
        text.replace("\r", "")
        .replace("\n", " ")
        .replace("\\", r"\\")
        .replace("[", r"\[")
        .replace("]", r"\]")
    )


def _escape_url(url: str) -> str:
    """Percent-encode the characters a Carve link destination cannot carry raw.

    BOTH PARENTHESES, and the opening one is the reason this is a function. The
    destination scan is balanced-paren-aware, so `.../Carve_(markup)` is already
    a working URL - but encoding only the closing paren turns it into
    `.../Carve_(markup%29`, whose `(` is now unbalanced, and the whole link
    falls back to literal text. Escaping half a balanced pair is worse than
    escaping neither.
    """
    return quote(url, safe=_URL_SAFE)


def _escape_block_start(text: str) -> str:
    """Keep literal text at a line start from opening a Carve block.

    Applies wherever the text begins a line: a paragraph, a list item after its
    marker, a quote line, an admonition body. A lone `+` there is a continuation
    marker.
    """
    # Indentation does not stop a block opener, so test what follows it.
    body = text.lstrip(" \t")
    if body != text:
        return text[: len(text) - len(body)] + _escape_block_start(body)
    if text == "+":
        return "\\+"
    if re.match(r"^=+ ", text):
        return f"\\{text}"
    if _BLOCK_START.match(text) or text == ":::":
        return f"\\{text}"
    return _ORDERED_BLOCK_START.sub(r"\1\\\2 ", text, count=1)


def _inline(
    nodes: tuple[Inline, ...],
    *,
    table: bool = False,
    active_marks: frozenset[str] = frozenset(),
    bracketed: bool = False,
) -> str:
    nodes = _merge_text_nodes(nodes)
    out = []
    previous_text_ends_percent = False
    for index, node in enumerate(nodes):
        following = nodes[index + 1] if index + 1 < len(nodes) else None
        if node.type == "text":
            value = _escape_before(_escape(node.text, bracketed=bracketed), following)
            if previous_text_ends_percent and node.text.startswith("%"):
                value = "\\" + value
            if table:
                value = value.replace("|", r"\|")
        elif node.type == "code":
            value = _code_span(node.text)
        elif node.type == "math":
            value = f"${_code_span(node.text)}"
        elif node.type == "link":
            url = _escape_url(node.url) if node.url else ""
            label = _inline(node.children, table=table, active_marks=active_marks, bracketed=True)
            value = f"[{label}]({url})"
        elif node.type == "substitute":
            # Carve 0.2 has no substitution arrow: a deletion followed by an
            # insertion is the spelling (U-069).
            old, new = (
                _inline(part, table=table, active_marks=active_marks | {mark}, bracketed=bracketed)
                for part, mark in ((node.children, "delete"), (node.replacement, "insert"))
            )
            value = f"{{-{old}-}}{{+{new}+}}"
        elif node.type == "footnote":
            note = _inline(node.children, table=table, active_marks=active_marks, bracketed=True)
            value = f"^[{note}]"
        else:
            marks = {
                # Braces force these marks regardless of whitespace or adjacent
                # word characters.  Bare delimiters are author-friendly, but a
                # model writer cannot assume the surrounding word boundaries.
                "strong": ("{*", "*}"),
                "emphasis": ("{/", "/}"),
                "underline": ("{_", "_}"),
                "strike": ("{~", "~}"),
                "highlight": ("{=", "=}"),
                "superscript": ("{^", "^}"),
                "subscript": ("{,", ",}"),
                "insert": ("{+", "+}"),
                "delete": ("{-", "-}"),
            }
            opening, closing = marks[node.type]
            children = _inline(
                node.children,
                table=table,
                active_marks=active_marks | {node.type},
                bracketed=bracketed,
            )
            previous = out[-1][-1] if out and out[-1] else ""
            next_character = (
                following.text[0]
                if following is not None and following.type == "text" and following.text
                else ""
            )
            safe_boundaries = (not previous or not previous.isalnum()) and (
                following is None
                or (
                    following.type == "text"
                    and (not next_character or not next_character.isalnum())
                )
            )
            # Only strong and emphasis keep a bare form in Carve 0.2; bare
            # underline, strike and highlight are text (U-065, U-066, U-067).
            if (
                safe_boundaries
                and node.type in {"strong", "emphasis"}
                and children
                and not children[0].isspace()
                and not children[-1].isspace()
            ):
                # Safe surrounding boundaries make braces unnecessary. Match
                # the released canonical writer while edge-whitespace content
                # and word-adjacent marks retain the forced spelling.
                opening, closing = opening[1:], closing[:-1]
            # Carve intentionally does not nest the same mark type. Nested
            # identical HTML elements are semantically redundant, so flatten
            # that model shape instead of emitting punctuation as text.
            value = children if node.type in active_marks else f"{opening}{children}{closing}"
        out.append(value)
        previous_text_ends_percent = node.type == "text" and node.text.endswith("%")
    return "".join(out)


def _code_span(text: str) -> str:
    # A raw newline would start a new line inside a list item or quote.
    text = text.replace("\r", "").replace("\n", " ")
    ticks = "`" * (max((len(m.group()) for m in re.finditer(r"`+", text)), default=0) + 1)
    # A delimiter directly touching a backtick-only edge is indistinguishable
    # from one longer delimiter. One interior space beside the backtick keeps
    # them apart and is not part of the value; each edge is judged on its own.
    left = " " if text.startswith("`") else ""
    right = " " if text.endswith("`") else ""
    return f"{ticks}{left}{text}{right}{ticks}"


def _escape_cell(text: str) -> str:
    """Keep literal text that fills a data cell from reading as table syntax."""
    if text.strip() == "^":
        return text.replace("^", r"\^")
    # A cell shaped like `---` or `:-:` would turn its row into a separator.
    if re.fullmatch(r":?-+:?", text):
        return re.sub(r"([:-])", r"\\\1", text)
    return text


def _table_rows(rows: list[list[dict[str, Any]]], width: int) -> list[str]:
    occupied = [0] * width
    # A cell that merges columns cannot merge rows too (C2-B-172).
    marks = [""] * width
    rendered_rows = []
    for row in rows:
        active = [remaining > 0 for remaining in occupied]
        cells = [mark if column else "" for column, mark in zip(active, marks, strict=True)]
        cursor = 0
        for cell in row:
            while active[cursor]:
                cursor += 1
            colspan = int(cell["colspan"])
            rowspan = int(cell["rowspan"])
            cells[cursor] = _escape_cell(_inline(cell["content"], table=True))
            for column in range(cursor, cursor + colspan):
                active[column] = True
                occupied[column] = max(occupied[column], rowspan)
                marks[column] = "^" if colspan == 1 else ""
                if column > cursor:
                    cells[column] = "<"
            cursor += colspan
        rendered_rows.append("| " + " | ".join(cells) + " |")
        occupied = [max(0, remaining - 1) for remaining in occupied]
    return rendered_rows


def _frontmatter(doc: Document) -> str:
    values = [("title", doc.title), ("author", doc.author), ("lang", doc.language)]
    present = [(key, value) for key, value in values if value is not None]
    if not present:
        return ""
    # C2-W-052: YAML frontmatter takes the bare `---` opener.
    lines = ["---"]
    for key, value in present:
        assert value is not None
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        lines.append(f'{key}: "{escaped}"')
    lines.append("---")
    return "\n".join(lines)


def _holds_quoted_code(nodes: tuple[Inline, ...]) -> bool:
    return any(
        (node.type in {"code", "math"} and '"' in node.text)
        or _holds_quoted_code(node.children)
        or _holds_quoted_code(node.replacement)
        for node in nodes
    )


def _admonition(data: dict[str, Any]) -> str:
    opener, title = f"::: {data['kind']}", _inline(data.get("title", ()))
    body = _escape_block_start(_inline(data["content"]))
    if not title.strip():
        return f"{opener}\n{body}\n:::"
    if _holds_quoted_code(data["title"]):
        # A quote inside code ends the quoted title, and code takes no escape.
        return f"{opener}\n*{title}*\n\n{body}\n:::"
    title = title.replace('"', '\\"')
    return f'{opener} "{title}"\n{body}\n:::'


def _block(block: Block) -> str:
    d = block.data
    if block.type == "heading":
        # C2-W-035: the canonical heading marker is `=`, one per level.
        heading = f"{'=' * d['level']} {_inline(d['content'])}"
        return f"{{#{d['id']}}}\n{heading}" if "id" in d else heading
    if block.type == "paragraph":
        paragraph = _escape_block_start(_inline(d["content"]))
        paragraph = _LINK_DEFINITION.sub(r"\\\g<0>", paragraph)
        return f"{{#{d['id']}}}\n{paragraph}" if "id" in d else paragraph
    if block.type == "list":
        lines = []
        for index, item in enumerate(d["items"]):
            marker = f"{d['start'] + index}." if d["ordered"] else "-"
            state = item.get("taskState")
            if state is None and "checked" in item:
                state = "x" if item["checked"] else " "
            task = f" [{state}]" if state is not None else ""
            content = _escape_block_start(_inline(item["content"]))
            if state is None:
                content = _TASK_MARKER.sub(r"\\\g<0>", content)
            lines.append(f"{marker}{task} {content}")
        return "\n".join(lines)
    if block.type == "code_block":
        text = d["text"]
        if text and not text.endswith("\n"):
            text += "\n"
        longest = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0)
        fence = "`" * max(3, longest + 1)
        info = d.get("language", "")
        return f"{fence}{info}\n{text}{fence}"
    if block.type == "quote":
        lines = "\n".join(
            f"> {_escape_block_start(line)}" if line else ">"
            for line in _inline(d["content"]).splitlines()
        )
        if "attribution" in d:
            lines += f"\n^ {_inline(d['attribution'])}"
        return lines
    if block.type == "table":
        markers = {"left": "", "right": "{>}", "center": "{~}"}
        alignments = d.get("alignments", ("left",) * len(d["headers"]))
        header = "".join(
            f"|={markers[alignment]} {_inline(cell, table=True)} "
            for cell, alignment in zip(d["headers"], alignments, strict=True)
        )
        rows = [header + "|"]
        rows.extend(_table_rows(d["rows"], len(d["headers"])))
        if "caption" in d:
            rows.append(f"^ {_inline(d['caption'])}")
        return "\n".join(rows)
    if block.type == "figure":
        alt = _escape_alt(d["alt"])
        src = _escape_url(d["src"])
        result = f"![{alt}]({src})"
        if "id" in d:
            # ADJACENT, with no space. An inline attribute qualifies the element
            # it touches; a space detaches it, and the braces then read as
            # literal text around a `#word` tag. `![a](b) {#fig-1}` rendered as
            # one paragraph holding an image, a stray tag and the caption line -
            # no figure, no id, no caption - while `![a](b){#fig-1}` renders the
            # figure the writer means.
            result += f"{{#{d['id']}}}"
        if "caption" in d:
            result += f"\n^ {_inline(d['caption'])}"
        return result
    if block.type == "admonition":
        return _admonition(d)
    if block.type == "thematic_break":
        return "***"
    if block.type == "page_break":
        return "{.page-break}\n***"
    raise AssertionError(f"unhandled block type: {block.type}")


def _is_task(item: dict[str, Any]) -> bool:
    return item.get("taskState") is not None or "checked" in item


def to_carve(document: Document, *, confidence_annotations: bool = False) -> str:
    """Serialize a validated document to stable Carve source."""
    sections = []
    frontmatter = _frontmatter(document)
    if frontmatter:
        sections.append(frontmatter)
    provenance = {entry.block: entry for entry in document.provenance}
    previous_block = None
    annotations = []
    for index, block in enumerate(document.blocks):
        rendered = _block(block)
        if not rendered:
            continue
        list_boundary = (
            block.type == "list"
            and previous_block is not None
            and previous_block.type == "list"
            and previous_block.data["ordered"] == block.data["ordered"]
            and _is_task(previous_block.data["items"][-1]) == _is_task(block.data["items"][0])
        )
        if list_boundary:
            # Only a run of three blank lines parts two lists (CARVE-P9-014);
            # a comment between them is erased before layout.
            sections[-1] += "\n\n"
        if confidence_annotations:
            entry = provenance.get(index)
            page = "unknown" if entry is None else str(entry.page)
            confidence = (
                "unknown"
                if entry is None or entry.confidence is None
                else f"{entry.confidence:.3f}"
            )
            corrected = entry is not None and HUMAN_CORRECTED_WARNING in entry.warnings
            score_name = "original-confidence" if corrected else "confidence"
            warnings = (
                []
                if entry is None
                else [warning for warning in entry.warnings if warning != HUMAN_CORRECTED_WARNING]
            )
            warning_count = f" warnings={len(warnings)}" if warnings else ""
            correction = " corrected" if corrected else ""
            annotations.append(
                f"%% pdf-to-carve block={index} page={page} "
                f"{score_name}={confidence}{warning_count}{correction}"
            )
        sections.append(rendered)
        previous_block = block
    if annotations:
        sections.append("\n\n".join(annotations))
    return "\n\n".join(sections).rstrip() + "\n" if sections else ""
