# Changelog

## Unreleased

## 0.2.5 - 2026-12-31

### Fixes

- A word hyphenated at a line end, a glyph for which the PDF names no character, or an empty cell in a bordered table with merged cells no longer stops the conversion. An unnamed glyph becomes `U+FFFD` with a warning (#95).
- Text over an image, such as a page background, no longer disappears with `--assets-dir`, and a frame around the page does not turn the page into a picture (#95).
- Text, lines and images that a PDF draws through a form or at another scale are read at the size and place the page shows (#94, #95).
- A space the page shows between two words of a browser's PDF, such as `use Tabs`, is no longer lost, and the margins of quotes and brackets in code add none (#97, #98).
- Text extraction keeps amounts such as `1.5 mg` at the start of a line, footnotes in lists, repeated chapter titles, tables with different captions, and links inside the document (#82).
- Image references are relative to the output file, so `--assets-dir` works outside its folder (#82).
- Code keeps the indentation that a PDF holds as spaces (#85).
- Text that looks like markup stays text: `[Status]: pending`, `--version`, `...`, `![](x)` and brackets in link labels and footnotes (#84).
- A code span keeps a space at its edge, a code block keeps blank lines at its end, and a table cell keeps bold text beside a word (#84).
- A cell that merges both rows and columns keeps the column merge. The lost row merge is a warning and the report entry `table-row-merge-lost` (#84).
- Hybrid mode accepts a visual repair only if it states what the text of the page states, so `Balance 10` cannot become `Balance 10 + 900` (#84).
- An invalid provider answer is an error and is not cached. Extraction JSON with `"version": true`, a row span past the last row, an alignment that is not a string, or a number beyond the float range is refused (#83).
- Cached answers are separate for each `--base-url`, and the correction workspace says when the browser could not store an edit (#84).
- A chart label with a number, such as `Feb 20` or `May 1`, cannot hide a value of the page (#90, #93, #95).
- A chart title counts only if the chart shows it (#88).

### Improvements

- Hybrid mode imports charts with several data sets when the page tells which number belongs to which label and data set (#88).
- Labels, data set names and titles of a chart may contain a number that the page sets apart from the values (#90). That includes a bold label beside a bold value (#92).
- The Python option `ConversionOptions.output_dir` sets the folder that image references are relative to (#82).

## 0.2.4 - 2026-12-19

### Fixes

- Strict validation (`--carve-command`) passes on text with literal markup characters such as `*not emphasis*`: the output now carries the escapes `carve fmt` writes. Text that lint flags even after `carve fmt`, such as a literal `<u>`, can still fail it (#79, markup-carve/carve#8355).
- Text indented before a block marker such as `:::`, `-` or `>` stays text instead of opening that block and losing words (#80).

### Improvements

- PDF conversion tests and Markdown examples now use carve-lang 0.2.3, built on Carve 0.2.3; the example outputs are unchanged (#77).

## 0.2.3 - 2026-12-15

### Improvements

- PDF conversion tests and Markdown examples now use carve-lang 0.2.2, built on Carve 0.2.2 (#76).

## 0.2.2 - 2026-12-14

### Fixes

- Requires carve-lang 0.2.1. carve-lang 0.3.0 was withdrawn from PyPI and republished as 0.2.1 with the same contents, so installs that asked for 0.3.0 could not resolve. (#73)

## 0.2.1 - 2026-12-12

PDF conversion is checked with the carve-lang 0.3.0 Python binding (republished as 0.2.1), which
embeds Carve 0.2.1 and reads AST 3.0 (#70).

### Fixes

- Converted Carve source passes the 0.2.1 engine validation suite (#70).


## 0.2.0 - 2026-12-04

### Breaking

- Converted documents are Carve 0.2 source: headings are written with `=`, YAML frontmatter opens with a bare `---`, underline, strike and highlight always keep their braces, and a substitution is written as a deletion followed by an insertion (`{-old-}{+new+}`) (#53).

### Fixes

- Converted PDF text now uses canonical Carve 0.2 escaping, so `--carve-command` accepts ordinary formulas and bracketed footnote marks; inferred heading levels also keep a continuous outline (#66).
- A page boundary is written as a `***` break with the `{.page-break}` attribute instead of an empty `::: page-break` div, so it survives conversion to other formats (#61).
- Extracted text that starts a line with `:: term` or `---yaml` stays text; before, it became a description list or a metadata block (#64).

**Full Changelog**: https://github.com/markup-carve/pdf-to-carve/compare/v0.1.10...v0.2.0

## 0.1.10 - 2026-11-12

Converted documents follow the Carve 0.1.13 engine: braced table alignment, `***` thematic breaks and a list boundary every engine reads.

### Breaking

- Aligned table cells are written with braced alignment (`|={>}`, `|={~}`); Carve engines before 0.1.13 do not read it (#51).

### Fixes

- Two adjacent lists of the same kind are kept apart with three blank lines instead of a comment the current engines ignore (#50).

### Improvements

- Thematic breaks are written as `***`, the spelling `carve fmt` writes (#50).
- Conversion examples and conformance checks use the published Carve 0.1.13 engine (#51).

**Full Changelog**: https://github.com/markup-carve/pdf-to-carve/compare/v0.1.9...v0.1.10

## 0.1.9 - 2026-10-26

Importer list items now preserve progress, blocked, and open-alias task states when converted to Carve.

### Improvements

- Task lists retain their authored state markers, including `[/]`, `[!]`, and `[_]` (#47).
- Conversion examples and conformance checks use the published Carve 0.1.12 engine (#47).

**Full Changelog**: https://github.com/markup-carve/pdf-to-carve/compare/v0.1.8...v0.1.9

## 0.1.8 - 2026-10-24

Conversion examples and conformance checks use the published Carve 0.1.12 engine through its Python binding.

### Improvements

- Rendered examples follow the latest table span, wrapped attribute, and continuation marker behavior.

**Full Changelog**: https://github.com/markup-carve/pdf-to-carve/compare/v0.1.7...v0.1.8

## 0.1.7 - 2026-10-24

- A list item or quote line holding only `+` keeps it as text (#39, #41).
- Text at the start of a list item, quote line or admonition body no longer
  opens a block, a dash-only table cell no longer drops its row, and `#` in
  text no longer becomes a tag or caption number (#42, #43).
- A newline inside inline code becomes a space instead of splitting a list item
  or quote (#42, #43).

## 0.1.6 - 2026-10-14

- Maintenance release. Conversion behavior is unchanged. The source archive
  updates its example Markdown to match the published Carve binding 0.1.8.

## 0.1.5 - 2026-10-02

- Deterministic text-mode conversion no longer crashes when a bordered table
  candidate puts two cells in one grid column; the candidate is rejected and
  conversion continues.
- Conversion results expose a version 2 importer-fidelity report for PDF and
  saved extraction JSON while retaining the existing diagnostics and warnings.
- Physical PDF and image imports fail closed as dropped/fallback when complete
  extraction fidelity cannot be verified.
- Failed validation of generated Carve is classified as dropped/fallback rather
  than degraded because the output is not safe to accept as a document.

## 0.1.4 - 2026-09-09

- Add an offline, side-by-side PDF/block correction workspace with page-aware
  navigation, undo, browser-local autosave and resume, corrected JSON download,
  and compact regression-fixture export.
- Keep browser editing local and require exported documents to pass the existing
  strict `--from-json` validator before serialization.

## 0.1.3 - 2026-09-07

- Publish a hash-pinned, stratified seven-document gold set with reproducible
  exact-document accuracy, character/word error rates, and edit counts.
- Add opt-in per-block confidence comments and a local interactive correction
  loop whose replacements must pass the extraction-model validator.
- Keep provider confidence unchanged through correction and document a
  pre-upload cloud-vision redaction workflow.

## 0.1.2 - 2026-08-24

### Conversion

- Keep footnote-like numbered text near a page bottom unless a matching raised
  reference exists, preventing ordinary numbered content from being dropped.
- Make deterministic PDF table alignment override conflicting hybrid vision
  guesses, as required by the evidence-precedence policy.
- Enforce the hybrid baseline prompt limit in UTF-8 bytes so non-ASCII PDF text
  cannot exceed the provider context budget.
- Bound positioned hybrid text evidence by UTF-8 bytes and fail explicitly when
  the configured budget cannot fit its truncation marker.
- Restrict extracted image assets to the requested PDF page range.
- Anchor internal PDF destinations on figure-only pages.
- Improve deterministic PDFium text extraction with document-relative heading
  levels, paragraph line joining, font-run styling, super/subscript, conservative
  unordered and ordered lists, monospaced code blocks, and simple table grids.
- Recover external link annotations, geometrically supported underline and
  highlight decoration, and conservative indented quotations in text mode.
- Infer strongly evidenced code languages and table-column alignment from text
  syntax and stable visual edges.
- Preserve obvious multi-part vector figures as cropped local PNG assets with
  alternative text derived only from their visible labels.
- Place embedded raster figures in document order, associate explicit nearby
  figure and table captions, and suppress repeated page furniture.
- Recover strong two-column reading order, internal page links, rotated text,
  and numeric superscript footnotes when their geometric evidence is complete.
- Extend strong-gutter reading order to three columns, join multiline footnote
  definitions, reuse identical raster assets across placements, anchor internal
  destinations without headings, and merge repeated table continuations across
  page breaks.
- Pair uniquely numbered footnotes across page boundaries and recover bordered
  table row/column spans only when enclosing cell geometry proves the grid.
- Supply PDF link destinations to hybrid extraction and strengthen visual
  guidance for code indentation, decoration, quotations, and diagrams.
- Reconcile hybrid repairs against deterministic text-mode output: wording
  changes are rejected, code repairs may change whitespace only, existing table
  alignment and asset references win, and semantic diagrams require confident
  bounding-box provenance.
- Preserve and remap deterministic and visual provenance through accepted hybrid
  structural repairs, and publish inference diagnostics separately from errors.
- Add a generated seven-document PDF regression corpus with hand-checked Carve
  answer keys and a repeatable 100-page performance profile.
- Drop internal links whose destination is outside the selected page range
  instead of emitting a dangling generated anchor.
- Keep hybrid baseline prompts within their stated byte budget even with large
  PDF metadata, and cache provider responses only after the reconciled document
  passes validation.
- Delimit multi-page cache keys, make concurrent cache writes collision-safe,
  and validate conversion modes, thresholds, portable IDs, language tokens,
  unique anchors, controls, and finite provenance numbers.

### Output

- Use released `carve-lang` 0.1.2 for development, examples and conformance
  checks, correct the exported package version to 0.1.2, and emit the current
  canonical bare mark form at unambiguous inline and table-cell boundaries.
- Escape literal block-opening punctuation before it can become unintended
  Carve headings, lists, quotes, containers, tables, or thematic breaks.
- Emit canonical no-space code-fence info strings and padded table header cells,
  and leave single percentage signs unescaped while protecting `%%` comments.
- Emit native Carve table-alignment markers from the extraction model.
- Bind a figure id to the image it names. The attribute was written one space
  away, which detaches it: the braces became literal text, the id became a
  `#word` tag, and the caption line never bound, so a figure with an id
  rendered as none of those things.
- Keep a link or asset path whose URL holds a parenthesis. Only the closing one
  was encoded, which unbalanced a pair the destination scan already handled and
  dropped the whole link to literal text.
- Percent-encode other unsafe link and asset-destination characters at the
  writer boundary so provider-controlled values cannot open new Carve lines.
- Resolve a bare `--carve-command carve` through `PATH` and run official checks
  through a closed temporary file so validation also works on Windows.

## 0.1.0 - 2026-08-12

First release.

### Conversion

- Convert born-digital PDFs with no AI involved: text, layout, and structure come
  from the PDF itself.
- Convert scans and document images through an optional OpenAI-compatible vision
  path, and pick per page automatically in `auto` mode.
- Add a hybrid mode that sends rendered pages together with positioned text
  evidence, for born-digital PDFs whose layout survives rendering better than
  extraction.
- Add opt-in authenticated CLI providers for when API billing is unavailable -
  Codex CLI and Claude CLI - each with isolated image access, permission-denial
  checks, and local validation of the returned JSON.

### Output

- Emit Carve through a deterministic writer over a strict, versioned extraction
  document - the model never writes Carve syntax - and verify the result with
  the official `carve fmt` / `carve lint` CLI when it is available.
- Emit native Carve math, canonical thematic and page breaks, logical table
  cells with validated rowspan/colspan grids, highlight, super/subscript, critic
  markup, footnotes, and admonitions.
- Recover legible diagrams and charts as editable typed code blocks rather than
  dropping them.
- Preserve plain underscores in figure alt text.

### Working with a conversion

- Save the provider-neutral extraction JSON and replay it without a second API
  call (`--save-json`, `--from-json`).
- Select pages (`--start-page`, `--end-page`) and cache provider responses by
  content (`--cache-dir`).
- Generate a self-contained, escaped HTML review report, and extract embedded
  raster assets.

### Safety and licensing

- Bound input size, page count, DPI, and provider-response size.
- Record per-block provenance, confidence, warnings, and evidence.
- Default to the permissively licensed PDFium backend, with PyMuPDF kept as an
  optional extra.
