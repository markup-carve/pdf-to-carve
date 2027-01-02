# pdf-to-carve

Convert born-digital PDFs, scanned PDFs, and document images into validated
[Carve](https://markup-carve.github.io/carve/) (`.crv`) source.

Library conversion results expose `result.report`, a schema-version-2 fidelity
envelope. Existing `diagnostics` and `warnings` remain available for compatibility.
Physical PDF and image inputs fail closed with a
`fidelity-unverified`/`dropped`/`fallback` finding; validated extraction JSON
can report cleanly when no recorded degradation exists.

The conversion does **not** pass through Markdown and does not ask an AI model
to write Carve syntax. Extraction produces a small, validated JSON document;
a deterministic writer produces Carve.

See [Why Carve over Markdown?](../docs/why-carve-over-markdown.md) and the
[equal-model complex-PDF benchmark](../docs/vision-benchmark-2026-08.md). The
[conversion examples](../examples/README.md) provide small before-and-after PDFs,
validated JSON, Carve, and Markdown for direct inspection.

For the broader extractor comparison, see the
[reproducible competitor benchmark](../benchmarks/competitors/REPORT.md), including
raw normalized outputs, pinned versions, completion failures, scoring code, and
methodological limitations.

The [stratified deterministic gold set](../benchmarks/gold/REPORT.md) publishes
exact-document accuracy plus character and word error rates by document class.

## Carve compatibility

Generated `.crv` files target the **Carve 0.2 specification**, in the
canonical spelling `carve fmt` writes for the constructs the converter
produces: `=` headings, a bare `---` frontmatter opener, braced underline,
strike and highlight, and a substitution written as a deletion followed by an
insertion (`{-old-}{+new+}`). The semantic round-trip tests use the
published `carve-lang` 0.2.4 Python binding (Carve 0.2.5) from the `dev` extra.

The writer is checked against that binding. See Carve's
[versioning policy](https://github.com/markup-carve/carve/blob/main/VERSIONING.md)
and [version map](https://github.com/markup-carve/carve/wiki/Version-Map) for
the relationship between specification, engine, and binding releases.

```text
PDF/image -> text, vision, or hybrid extraction -> document JSON -> Carve writer
                                                               -> carve fmt/lint
                                                               -> review report
```

## Install

Python 3.10 or newer is required.

```bash
pip install pdf-to-carve
```

For development:

```bash
git clone https://github.com/markup-carve/pdf-to-carve.git
cd pdf-to-carve
uv sync --extra dev
```

## Use

Auto mode uses deterministic PDF text extraction when a page has enough usable
text, otherwise it selects vision:

```bash
pdf-to-carve document.pdf -o document.crv
```

Force a mode or select pages:

```bash
pdf-to-carve document.pdf --mode text --start-page 2 --end-page 8
OPENAI_API_KEY=... pdf-to-carve scan.pdf --mode vision --model gpt-4o-mini
OPENAI_API_KEY=... pdf-to-carve complex.pdf --mode hybrid --cache-dir .cache/pdf-to-carve
pdf-to-carve complex.pdf --mode hybrid --provider codex-cli --model gpt-5.6-sol
pdf-to-carve complex.pdf --mode hybrid --provider claude-cli --model sonnet
pdf-to-carve page.png --mode vision -o page.crv
```

Hybrid mode sends both rendered pages and positioned text evidence. It is useful
for complex born-digital PDFs where text extraction preserves spelling but loses
layout. Vision requests are capped at 20 pages by default; use `--max-pages` and
`--dpi` to tune the request explicitly.

`--provider codex-cli` uses an existing authenticated Codex CLI installation
when API billing is unavailable. It launches an ephemeral, read-only session,
ignores repository rules and user configuration, validates the returned JSON
locally, and otherwise uses the same hybrid pipeline. This is still a remote AI
request—not local inference—and requires an image-capable Codex model.

`--provider claude-cli` similarly uses an existing authenticated Claude Code
installation. It defaults to `sonnet`, disables project customizations and
session persistence, exposes only Claude's `Read` tool, and grants that tool
access only to isolated copies of the rendered pages. Any permission denial,
CLI error, non-JSON response, or locally invalid document fails the conversion.
It is also a remote AI request and is intended for explicit local use.

Use `--base-url` with an OpenAI-compatible Chat Completions endpoint. The
configured model must accept image inputs and JSON-object response format.
Transient network, rate-limit, and server failures are retried three times by
default; adjust this with `--retries`.

Save the provider-neutral extraction result and replay it without an API call:

```bash
pdf-to-carve scan.pdf --mode vision --save-json scan.crv.json -o scan.crv
pdf-to-carve scan.crv.json --from-json -o rebuilt.crv
```

Surface confidence beside each generated block and run the local validated
correction loop over uncertain or warned blocks:

```bash
pdf-to-carve scan.crv.json --from-json --correct \
  --save-json corrected.json --annotate-confidence -o corrected.crv
```

The annotations are Carve comments and contain block number, page, confidence,
and warning count - never evidence text. Blocks without provenance are marked
with unknown page and confidence. The correction loop
accepts only extraction-model JSON that passes the same strict validation as a
provider response. See the [review workflow](../docs/review-workflow.md).

For side-by-side PDF review with undo, autosave/resume, and corrected-fixture
export, generate an offline workspace:

```bash
pdf-to-carve scan.crv.json --from-json --source-pdf scan.pdf \
  --correction-html correction.html -o preview.crv
```

Exported corrected JSON is strictly validated by replaying it with `--from-json`.
See the [browser correction workflow](../docs/review-workflow.md#browser-correction-workspace).

Generate a self-contained local review report and extract embedded raster assets:

```bash
pdf-to-carve report.pdf --mode hybrid -o report.crv \
  --review-html review.html --assets-dir assets --save-json report.crv.json
```

The report escapes all document content and includes the generated source,
validated JSON, provenance coverage, and warning count. See the
[review workflow](../docs/review-workflow.md).

For the strongest check, point to the official Carve CLI. The converter passes
its output through that CLI's `carve fmt` first and writes the result, then
returns exit status 2 if `carve fmt --check` or `carve lint` reports a problem.
Without a CLI, the writer escapes every character that could start markup
(`\*literal\*`). Carve defines the minimal escape set by reparsing, so only
the formatter can write it (`\*literal*`); the two spellings render the same.

```bash
pdf-to-carve document.pdf -o document.crv --carve-command carve
```

## When AI is used

AI is deliberately narrow and optional:

- Text PDFs use PDFium by default and make no network request.
- Scans, images, and complex layouts use one document-level vision request.
- Hybrid mode gives the model bounded positioned-text evidence alongside images.
- The model returns JSON, never executable content or final Carve syntax.
- JSON can be inspected, versioned, corrected, and replayed offline.
- No agents, embeddings, vector store, or automatic rewriting are involved.

Auto mode currently uses text coverage as its conservative routing signal.
Complex born-digital tables can still benefit from explicitly selecting
`--mode vision`.

## Extraction model

The version-1 model accepts headings, paragraphs, flat lists, code blocks,
quotes, admonitions, spanning tables, figures, thematic breaks, and page breaks.
A page break is written as a thematic break with the class `page-break`
(`{.page-break}` on the line above `***`), which renders as `<hr class="page-break">`.
Inline content can represent text, common decoration, super/subscript, critic
markup, inline footnotes, code, math, and links.
Optional provenance records associate a block with a page, bounding box,
confidence, warnings, and short evidence for review without affecting Carve output.
Unknown fields and malformed nodes fail closed with a precise JSON path.
The machine-readable contract is
[`document-v1.schema.json`](../src/pdf_to_carve/document-v1.schema.json).

This is intentionally smaller than the complete Carve AST. It describes what
document extraction can establish reliably, while the writer owns syntax and
escaping. The contract can evolve by adding a new version.

## Limitations

- Deterministic text mode uses document-relative font sizes and positioned text
  to recover headings, wrapped paragraphs, conservative lists and simple tables,
  monospaced code blocks, bold/italic runs, super/subscript, external link
  annotations, geometrically supported underline/highlight, and conservative
  indented quotations. It conservatively infers strongly evidenced code
  languages and table alignment. With `--assets-dir`, it also preserves obvious
  multi-part vector figures as cropped PNGs with visible-label alt text and
  places embedded raster figures. Repeated headers, footers and page numbers,
  strong two- and three-column layouts, explicit captions, internal page links,
  rotated text, multiline numeric superscript footnotes, reused raster assets,
  and repeated multi-page table continuations are handled conservatively. Text in
  a page margin is left out where it repeats on several pages. It may differ in a
  page number (`Page 3`, `3 / 12`, a `3` that stands alone), but not in another
  number, and a line with an amount of money is kept. A repeated table header in
  the top margin is left out as well. It does
  not invent code indentation (it keeps leading spaces that the PDF holds in the
  same text object as the code line), reconstruct arbitrary diagram semantics, or
  guess ambiguous unbordered table spans. Bordered spans are recovered only when
  enclosing cell geometry proves their row and column extent.
- Some PDFs name no character for a glyph. Text mode writes U+FFFD in its place and
  reports a warning.
- Vision accuracy and cost depend on the selected provider and model.
- Hybrid mode uses deterministic text extraction as its trusted baseline. Model
  wording changes are discarded; code may change whitespace only. Structural
  diagrams require high-confidence positional provenance. Chart labels with a
  number also have to stand apart from the values, such as in another column. An
  empty text node in the extraction JSON marks a column gap between two styled
  texts or, in hybrid mode, inside one text of the PDF; it adds nothing to the
  Carve output. Deterministic
  table alignment and extracted asset references take precedence. Accepted
  repairs retain remapped provenance, and rejected repairs appear in diagnostics.
- `--assets-dir` extracts and deduplicates embedded raster images. The PDFium
  text path additionally crops clear multi-part vector figures; ambiguous figure
  regions and exact provider-placeholder matching remain manual review steps.
  Image references are written relative to the folder of the `-o` file, or to
  the current folder without `-o`.
- Very large PDFs may exceed a provider's request limits. Select a page range.
- PDF content is untrusted input. Review converted documents before publishing.

See [privacy and security](../docs/privacy-security.md), including the cloud-vision
redaction checklist, before processing sensitive files.
For distribution planning, see the
[PDF backend licensing options](../docs/dependency-licensing.md).

The default PDFium backend is permissively licensed. Install the optional
PyMuPDF compatibility backend when exact legacy behavior is required:

```bash
pip install 'pdf-to-carve[pymupdf]'
pdf-to-carve document.pdf --pdf-backend pymupdf
```

## Development

Contributor setup, testing, and maintenance notes are in the [development guide](../docs/development.md).
