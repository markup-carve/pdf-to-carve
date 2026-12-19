"""Deterministic writer from the extraction model to conservative Carve."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from .model import HUMAN_CORRECTED_WARNING, Block, Document, Inline

_PUNCTUATION = re.compile(r"[\\/*~{}<>`#\[]")
_LINK = re.compile(r"\[[^\]\n]+\]\([^\n)]*\)")
_REFERENCE = re.compile(r"\[[^\]\n]+\]\[[^\]\n]+\]")
_INLINE_NOTE = re.compile(r"\^\[[^\]\n]+\]")
_NOTE_REFERENCE = re.compile(r"\[\^[^\]\n]+\]")
_BLOCK_START = re.compile(r"^(?:[-+>:] |:: |\||:::)")
_ORDERED_BLOCK_START = re.compile(r"^([A-Za-z0-9]+)([.)]) ")
_URL_SAFE = "/:#?&=@[]!$'*+,;%-._~"


def _escape(text: str) -> str:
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
    return escaped.replace("%%", r"\%%")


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
    marker, and `\\---` would still render an en dash, so each dash is escaped.
    """
    # Indentation does not stop a block opener, so test what follows it.
    body = text.lstrip(" \t")
    if body != text:
        return text[: len(text) - len(body)] + _escape_block_start(body)
    if text == "+":
        return "\\+"
    # `---yaml` and `--- x` open a typed metadata block, so any leading run counts.
    dashes = re.match(r"-{3,}", text)
    if dashes:
        return dashes.group().replace("-", "\\-") + text[dashes.end() :]
    if re.match(r"^=+ ", text):
        return f"\\{text}"
    if _BLOCK_START.match(text) or text == ":::":
        return f"\\{text}"
    return _ORDERED_BLOCK_START.sub(r"\1\\\2 ", text, count=1)


def _inline(
    nodes: tuple[Inline, ...], *, table: bool = False, active_marks: frozenset[str] = frozenset()
) -> str:
    nodes = _merge_text_nodes(nodes)
    out = []
    previous_text_ends_percent = False
    for index, node in enumerate(nodes):
        if node.type == "text":
            value = _escape(node.text)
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
            value = f"[{_inline(node.children, table=table, active_marks=active_marks)}]({url})"
        elif node.type == "substitute":
            # Carve 0.2 has no substitution arrow: a deletion followed by an
            # insertion is the spelling (U-069).
            old = _inline(node.children, table=table, active_marks=active_marks | {"delete"})
            new = _inline(node.replacement, table=table, active_marks=active_marks | {"insert"})
            value = f"{{-{old}-}}{{+{new}+}}"
        elif node.type == "footnote":
            value = f"^[{_inline(node.children, table=table, active_marks=active_marks)}]"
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
            children = _inline(node.children, table=table, active_marks=active_marks | {node.type})
            previous = out[-1][-1] if out and out[-1] else ""
            following = nodes[index + 1] if index + 1 < len(nodes) else None
            next_character = (
                following.text[0]
                if following is not None and following.type == "text" and following.text
                else ""
            )
            safe_boundaries = table or (
                (not previous or not previous.isalnum())
                and (
                    following is None
                    or (
                        following.type == "text"
                        and (not next_character or not next_character.isalnum())
                    )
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
    # from one longer delimiter. Carve follows the familiar code-span padding
    # rule: one interior space disambiguates it and is not part of the value.
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{padding}{text}{padding}{ticks}"


def _escape_separator_cell(text: str) -> str:
    """A data cell shaped like `---` or `:-:` would turn its row into a separator."""
    if re.fullmatch(r":?-+:?", text):
        return re.sub(r"([:-])", r"\\\1", text)
    return text


def _table_rows(rows: list[list[dict[str, Any]]], width: int) -> list[str]:
    occupied = [0] * width
    rendered_rows = []
    for row in rows:
        active = [remaining > 0 for remaining in occupied]
        cells = ["^" if column else "" for column in active]
        cursor = 0
        for cell in row:
            while active[cursor]:
                cursor += 1
            colspan = int(cell["colspan"])
            rowspan = int(cell["rowspan"])
            cells[cursor] = _escape_separator_cell(_inline(cell["content"], table=True))
            for column in range(cursor, cursor + colspan):
                active[column] = True
                occupied[column] = max(occupied[column], rowspan)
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


def _block(block: Block) -> str:
    d = block.data
    if block.type == "heading":
        # C2-W-035: the canonical heading marker is `=`, one per level.
        heading = f"{'=' * d['level']} {_inline(d['content'])}"
        return f"{{#{d['id']}}}\n{heading}" if "id" in d else heading
    if block.type == "paragraph":
        paragraph = _escape_block_start(_inline(d["content"]))
        return f"{{#{d['id']}}}\n{paragraph}" if "id" in d else paragraph
    if block.type == "list":
        lines = []
        for index, item in enumerate(d["items"]):
            marker = f"{d['start'] + index}." if d["ordered"] else "-"
            state = item.get("taskState")
            if state is None and "checked" in item:
                state = "x" if item["checked"] else " "
            task = f" [{state}]" if state is not None else ""
            lines.append(f"{marker}{task} {_escape_block_start(_inline(item['content']))}")
        return "\n".join(lines)
    if block.type == "code_block":
        text = d["text"].rstrip("\n")
        longest = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0)
        fence = "`" * max(3, longest + 1)
        info = d.get("language", "")
        return f"{fence}{info}\n{text}\n{fence}"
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
        title = f"*{_inline(d['title'])}*\n\n" if "title" in d else ""
        return f"::: {d['kind']}\n{title}{_escape_block_start(_inline(d['content']))}\n:::"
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
