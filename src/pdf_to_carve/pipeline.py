"""Conversion orchestration with explicit deterministic and vision paths."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .cache import JsonCache, cache_key
from .extract import extract_text_pdf as pymupdf_extract_text
from .extract import text_coverage as pymupdf_text_coverage
from .layout import _pymupdf, evidence_prompt
from .layout import extract_embedded_images as pymupdf_extract_images
from .layout import positioned_text as pymupdf_positioned_text
from .model import HUMAN_CORRECTED_WARNING, Document, DocumentError
from .pdfium_backend import extract_embedded_images as pdfium_extract_images
from .pdfium_backend import extract_text_pdf as pdfium_extract_text
from .pdfium_backend import positioned_text as pdfium_positioned_text
from .pdfium_backend import render_pages as pdfium_render_pages
from .pdfium_backend import text_coverage as pdfium_text_coverage
from .reconcile import reconcile_hybrid
from .serialize import to_carve
from .vision import (
    SYSTEM_PROMPT,
    transcribe_images,
    transcribe_images_claude,
    transcribe_images_codex,
)


@dataclass(frozen=True)
class ConversionOptions:
    mode: Literal["auto", "text", "vision", "hybrid"] = "auto"
    start_page: int = 1
    end_page: int | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str = "https://api.openai.com/v1"
    text_threshold: float = 80.0
    retries: int = 3
    carve_command: str | None = None
    dpi: int = 180
    max_pages: int = 20
    cache_dir: Path | None = None
    use_cache: bool = True
    assets_dir: Path | None = None
    max_input_mb: int = 100
    provider: Literal["openai", "codex-cli", "claude-cli"] = "openai"
    pdf_backend: Literal["pdfium", "pymupdf"] = "pdfium"
    confidence_annotations: bool = False
    # The folder the output is written to; asset references are relative to it.
    output_dir: Path | None = None


@dataclass(frozen=True)
class MigrationDiagnostic:
    code: str
    message: str
    severity: Literal["info", "warning", "error"]
    fidelity: Literal["preserved", "normalized", "degraded", "dropped"]
    confidence: Literal["exact", "inferred", "fallback"]
    path: str | None = None

    def as_dict(self) -> dict[str, str]:
        result = {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "fidelity": self.fidelity,
            "confidence": self.confidence,
        }
        if self.path is not None:
            result["path"] = self.path
        return result


@dataclass(frozen=True)
class MigrationReport:
    schema_version: int
    source_format: str
    diagnostics: tuple[MigrationDiagnostic, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "sourceFormat": self.source_format,
            "diagnostics": [item.as_dict() for item in self.diagnostics],
        }


@dataclass(frozen=True)
class ConversionResult:
    source: str
    document: Document
    mode: str
    diagnostics: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    source_format: Literal["pdf", "image", "pdf-extraction-json"] = "pdf"

    @property
    def report(self) -> MigrationReport:
        findings = (
            (
                (
                    MigrationDiagnostic(
                        "fidelity-unverified",
                        "Physical-document extraction fidelity is not fully measurable; "
                        "dropped is a conservative worst-case release-gate classification",
                        "warning",
                        "dropped",
                        "fallback",
                    ),
                )
                if self.source_format in ("pdf", "image")
                else ()
            )
            + tuple(
                MigrationDiagnostic("validation-failed", message, "error", "dropped", "fallback")
                for message in self.diagnostics
            )
            + tuple(
                MigrationDiagnostic(
                    "extraction-inferred", message, "warning", "degraded", "inferred"
                )
                for message in self.document.diagnostics
            )
        )
        findings += tuple(
            MigrationDiagnostic(
                "block-extraction-inferred",
                warning,
                "warning",
                "degraded",
                "inferred",
                f"/blocks/{entry.block}",
            )
            for entry in self.document.provenance
            for warning in entry.warnings
            if warning != HUMAN_CORRECTED_WARNING
        )
        findings += tuple(
            MigrationDiagnostic(
                "table-row-merge-lost", message, "warning", "degraded", "exact", f"/blocks/{index}"
            )
            for index, message in _lost_row_merges(self.document)
        )
        return MigrationReport(2, self.source_format, findings)


# Text that a document cannot hold: control characters and halves of a character pair.
_UNREADABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")


def _readable(value: Any) -> Any:
    """Show a glyph for which the PDF names no character as a replacement character."""
    if isinstance(value, str):
        return _UNREADABLE.sub("\N{REPLACEMENT CHARACTER}", value)
    if isinstance(value, list):
        return [_readable(item) for item in value]
    if isinstance(value, dict):
        return {key: item if key == "src" else _readable(item) for key, item in value.items()}
    return value


def _extracted(raw: dict[str, Any]) -> dict[str, Any]:
    """Return the text of a PDF as a valid document, with a note on glyphs it does not name."""
    readable = _readable(raw)
    if "\N{REPLACEMENT CHARACTER}" in json.dumps(readable, ensure_ascii=False):
        note = "the PDF names no character for some glyphs; the text holds U+FFFD instead"
        readable["diagnostics"] = [*readable.get("diagnostics", []), note]
    return readable


def _short_source(source: str) -> str:
    return "/".join(source.split("/")[-2:])


def _restore_sources(baseline: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """Put back the asset paths that `_baseline_prompt` shortened."""
    sources = {
        _short_source(block["src"]): block["src"]
        for block in baseline["blocks"]
        if block["type"] == "figure"
    }
    blocks = answer.get("blocks")
    if not sources or not isinstance(blocks, list):
        return answer
    restored = [
        {**block, "src": sources.get(block["src"], block["src"])}
        if isinstance(block, dict) and isinstance(block.get("src"), str)
        else block
        for block in blocks
    ]
    return {**answer, "blocks": restored}


def _baseline_prompt(document: dict[str, Any], max_bytes: int = 60_000) -> str:
    """Return valid, bounded baseline JSON for visual repair guidance."""

    def size(value: dict[str, Any]) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    envelope: dict[str, Any] = {"version": document.get("version", 1), "blocks": []}
    truncated = False
    for key in ("title", "author", "language"):
        if key in document:
            candidate = {**envelope, key: document[key], "truncated": True}
            if size(candidate) <= max_bytes:
                envelope[key] = document[key]
            else:
                truncated = True
    for block in document.get("blocks", []):
        if block.get("type") == "figure":
            # Folder names of this computer are no business of the provider.
            block = {**block, "src": _short_source(block["src"])}
        candidate = {**envelope, "blocks": [*envelope["blocks"], block], "truncated": True}
        if size(candidate) > max_bytes:
            truncated = True
            break
        candidate.pop("truncated")
        envelope = candidate
    if truncated:
        envelope["truncated"] = True
    encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("baseline prompt budget is too small")
    return encoded


def _lost_row_merges(document: Document) -> list[tuple[int, str]]:
    """Name the table cells whose row merge Carve cannot spell beside their column merge."""
    return [
        (
            index,
            f"row {y} merges {cell['colspan']} columns and {cell['rowspan']} rows; "
            "only the column merge is kept",
        )
        for index, block in enumerate(document.blocks)
        if block.type == "table"
        for y, row in enumerate(block.data["rows"], 1)
        for cell in row
        if cell["rowspan"] > 1 and cell["colspan"] > 1
    ]


def _document_warnings(document: Document) -> tuple[str, ...]:
    warnings = list(document.diagnostics)
    warnings.extend(f"block {index}: {message}" for index, message in _lost_row_merges(document))
    warnings.extend(
        f"block {entry.block}: {warning}"
        for entry in document.provenance
        for warning in entry.warnings
        if warning != HUMAN_CORRECTED_WARNING
    )
    return tuple(warnings)


def _render_pages(
    path: Path, directory: Path, start: int, end: int | None, *, dpi: int, max_pages: int
) -> list[Path]:
    if path.suffix.lower() != ".pdf":
        return [path]
    pymupdf = _pymupdf()
    doc = pymupdf.open(path)
    try:
        last = doc.page_count if end is None else min(end, doc.page_count)
        if start < 1 or start > last:
            raise ValueError(f"invalid page range {start}-{last} for {doc.page_count} pages")
        if last - start + 1 > max_pages:
            raise ValueError(f"selected range has {last - start + 1} pages; maximum is {max_pages}")
        result = []
        for number in range(start - 1, last):
            target = directory / f"page-{number + 1}.png"
            doc[number].get_pixmap(dpi=dpi, alpha=False).save(target)
            result.append(target)
        return result
    finally:
        doc.close()


def _executable(command: str) -> str:
    expanded = Path(command).expanduser()
    if expanded.is_absolute() or expanded.parent != Path("."):
        return str(expanded.resolve())
    executable = shutil.which(command)
    if executable is None:
        raise FileNotFoundError(f"Carve CLI was not found: {command}")
    return executable


def _tree(ast: bytes) -> object:
    tree = json.loads(ast)
    tree.pop("srcByteLength", None)
    return tree


def _run_bytes(executable: str, args: list[str], source: str) -> bytes | None:
    with tempfile.TemporaryDirectory(prefix="pdf-to-carve-fmt-") as directory:
        source_path = Path(directory) / "document.crv"
        source_path.write_text(source, encoding="utf-8", newline="")
        # Bytes, not text mode: universal newlines would turn a code block's `\r` into `\n`.
        completed = subprocess.run(
            [executable, *args, str(source_path)], capture_output=True, check=False
        )
    return None if completed.returncode or not completed.stdout else completed.stdout


def _clean(executable: str, source: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="pdf-to-carve-lint-") as directory:
        source_path = Path(directory) / "document.crv"
        source_path.write_text(source, encoding="utf-8", newline="")
        linted = subprocess.run(
            [executable, "lint", str(source_path)], capture_output=True, check=False
        )
    return linted.returncode == 0


def _canonical_source(source: str, command: str) -> str:
    """Return `carve fmt` output when it keeps the tree, else the source unchanged.

    The writer escapes conservatively. Carve 0.2 defines the minimal escape set by
    reparse (C2-W-010), so only the official formatter can supply it. Writer output
    that fails lint, or whose tree fmt changes (C2-W-008), is kept as written so
    `_official_check` reports it instead of a repaired copy hiding the defect.
    """
    executable = _executable(command)
    if not _clean(executable, source):
        return source
    formatted = _run_bytes(executable, ["fmt"], source)
    if formatted is None:
        return source
    canonical = formatted.decode("utf-8")
    if canonical == source:
        return source
    before = _run_bytes(executable, ["ast", "--no-positions"], source)
    after = _run_bytes(executable, ["ast", "--no-positions"], canonical)
    if before is None or after is None or _tree(before) != _tree(after):
        return source
    return canonical


def _checked(source: str, command: str) -> tuple[str, tuple[str, ...]]:
    source = _canonical_source(source, command)
    return source, _official_check(source, command)


def _official_check(source: str, command: str) -> tuple[str, ...]:
    executable = _executable(command)
    with tempfile.TemporaryDirectory(prefix="pdf-to-carve-check-") as directory:
        source_path = Path(directory) / "document.crv"
        source_path.write_text(source, encoding="utf-8", newline="")
        formatted = subprocess.run(
            [executable, "fmt", "--check", str(source_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        linted = subprocess.run(
            [executable, "lint", str(source_path)], capture_output=True, text=True, check=False
        )
    messages = []
    if formatted.returncode:
        messages.append(
            (formatted.stderr or formatted.stdout).strip() or "carve fmt rejected output"
        )
    if linted.returncode:
        messages.append((linted.stderr or linted.stdout).strip() or "carve lint rejected output")
    return tuple(messages)


def convert(path: Path, options: ConversionOptions | None = None) -> ConversionResult:
    if options is None:
        options = ConversionOptions()
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    if options.max_input_mb < 1:
        raise ValueError("max_input_mb must be positive")
    if options.mode not in ("auto", "text", "vision", "hybrid"):
        raise ValueError(f"unsupported conversion mode: {options.mode}")
    if not math.isfinite(options.text_threshold) or options.text_threshold < 0:
        raise ValueError("text_threshold must be a finite non-negative number")
    if path.stat().st_size > options.max_input_mb * 1024 * 1024:
        raise ValueError(f"input exceeds the {options.max_input_mb} MiB safety limit")
    is_pdf = path.suffix.lower() == ".pdf"
    if options.provider not in ("openai", "codex-cli", "claude-cli"):
        raise ValueError(f"unsupported vision provider: {options.provider}")
    model = options.model or ("sonnet" if options.provider == "claude-cli" else "gpt-4o-mini")
    if options.pdf_backend not in ("pdfium", "pymupdf"):
        raise ValueError(f"unsupported PDF backend: {options.pdf_backend}")
    extract_text = pdfium_extract_text if options.pdf_backend == "pdfium" else pymupdf_extract_text
    coverage = pdfium_text_coverage if options.pdf_backend == "pdfium" else pymupdf_text_coverage
    positioned = (
        pdfium_positioned_text if options.pdf_backend == "pdfium" else pymupdf_positioned_text
    )
    extract_images = (
        pdfium_extract_images if options.pdf_backend == "pdfium" else pymupdf_extract_images
    )
    cache_write: tuple[JsonCache, str, dict[str, Any]] | None = None
    selected = options.mode
    if selected == "auto":
        selected = (
            "text"
            if is_pdf
            and coverage(path, options.start_page, options.end_page) >= options.text_threshold
            else "vision"
        )
    if selected == "text":
        if not is_pdf:
            raise ValueError("text mode supports PDF input only")
        raw = _extracted(
            pdfium_extract_text(
                path,
                options.start_page,
                options.end_page,
                options.assets_dir,
                options.output_dir,
            )
            if options.pdf_backend == "pdfium"
            else extract_text(path, options.start_page, options.end_page)
        )
    else:
        if options.dpi < 72 or options.dpi > 400:
            raise ValueError("dpi must be between 72 and 400")
        if options.max_pages < 1:
            raise ValueError("max_pages must be positive")
        with tempfile.TemporaryDirectory(prefix="pdf-to-carve-") as temp:
            images = (
                pdfium_render_pages(
                    path,
                    Path(temp),
                    options.start_page,
                    options.end_page,
                    dpi=options.dpi,
                    max_pages=options.max_pages,
                )
                if is_pdf and options.pdf_backend == "pdfium"
                else _render_pages(
                    path,
                    Path(temp),
                    options.start_page,
                    options.end_page,
                    dpi=options.dpi,
                    max_pages=options.max_pages,
                )
            )
            context = None
            baseline = None
            if selected == "hybrid":
                if not is_pdf:
                    raise ValueError("hybrid mode supports PDF input only")
                baseline = _extracted(
                    pdfium_extract_text(
                        path,
                        options.start_page,
                        options.end_page,
                        options.assets_dir,
                        options.output_dir,
                        gaps=True,
                    )
                    if options.pdf_backend == "pdfium"
                    else extract_text(path, options.start_page, options.end_page)
                )
                evidence = positioned(path, options.start_page, options.end_page)
                context = evidence_prompt(_readable(evidence))
                baseline_json = _baseline_prompt(baseline)
                context += f"\nTRUSTED TEXT-MODE BASELINE JSON:\n{baseline_json}"
                context += (
                    "\nReturn a visually repaired document, preserving baseline wording exactly. "
                    "Only whitespace in code may change. Include exactly one provenance entry per "
                    "repaired or visually reconstructed block, using a defensible page, bbox, "
                    "confidence, and warnings."
                )
            cache = JsonCache(options.cache_dir) if options.cache_dir else None
            endpoint = options.base_url.rstrip("/") if options.provider == "openai" else ""
            if endpoint == ConversionOptions.base_url:
                endpoint = ""
            key = cache_key(
                files=images,
                model=f"{options.provider}:{model}{endpoint and '@' + endpoint}",
                prompt=f"{SYSTEM_PROMPT}\n{context or ''}",
            )
            raw = cache.get(key) if cache and options.use_cache else None
            if raw is not None and not _valid(raw):
                raw = None  # An older version stored it unchecked.
            cache_miss = raw is None
            if raw is None:
                if options.provider == "codex-cli":
                    raw = transcribe_images_codex(images, model=model, context=context)
                elif options.provider == "claude-cli":
                    raw = transcribe_images_claude(images, model=model, context=context)
                else:
                    raw = transcribe_images(
                        images,
                        model=model,
                        api_key=options.api_key,
                        base_url=options.base_url,
                        retries=options.retries,
                        context=context,
                    )
            if cache_miss:
                Document.from_json(raw)
            if cache and options.use_cache and cache_miss:
                cache_write = (cache, key, raw)
            if selected == "hybrid" and baseline is not None:
                raw = reconcile_hybrid(baseline, _restore_sources(baseline, raw))
    if (
        options.assets_dir
        and is_pdf
        and not (selected == "text" and options.pdf_backend == "pdfium")
    ):
        extract_images(path, options.assets_dir, options.start_page, options.end_page)
    document = Document.from_json(raw)
    if cache_write:
        cache_write[0].put(cache_write[1], cache_write[2])
    source = to_carve(document, confidence_annotations=options.confidence_annotations)
    diagnostics: tuple[str, ...] = ()
    if options.carve_command:
        source, diagnostics = _checked(source, options.carve_command)
    source_format = "pdf" if path.suffix.lower() == ".pdf" else "image"
    return ConversionResult(
        source, document, selected, diagnostics, _document_warnings(document), source_format
    )


def _valid(raw: dict[str, Any]) -> bool:
    try:
        Document.from_json(raw)
    except DocumentError:
        return False
    return True


def convert_json(
    path: Path, carve_command: str | None = None, *, confidence_annotations: bool = False
) -> ConversionResult:
    document = Document.from_json(json.loads(path.read_text(encoding="utf-8")))
    return convert_document(
        document, carve_command=carve_command, confidence_annotations=confidence_annotations
    )


def convert_document(
    document: Document,
    *,
    carve_command: str | None = None,
    confidence_annotations: bool = False,
) -> ConversionResult:
    """Serialize an already validated document, optionally running official checks."""
    source = to_carve(document, confidence_annotations=confidence_annotations)
    diagnostics: tuple[str, ...] = ()
    if carve_command:
        source, diagnostics = _checked(source, carve_command)
    return ConversionResult(
        source,
        document,
        "json",
        diagnostics,
        _document_warnings(document),
        "pdf-extraction-json",
    )
