"""Command-line interface."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .correct import correct_interactively
from .model import document_to_json
from .pipeline import ConversionOptions, convert, convert_document, convert_json
from .review import validate_source_pdf, write_correction_workspace, write_review


def _unit_interval(value: str) -> float:
    result = float(value)
    if not 0 <= result <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert PDF or image documents to Carve")
    parser.add_argument("input", type=Path, help="PDF, image, or extraction JSON")
    parser.add_argument("-o", "--output", type=Path, help="output .crv path (default: stdout)")
    parser.add_argument("--mode", choices=("auto", "text", "vision", "hybrid"), default="auto")
    parser.add_argument("--from-json", action="store_true", help="serialize saved extraction JSON")
    parser.add_argument("--save-json", type=Path, help="save the validated extraction model")
    parser.add_argument("--start-page", type=int, default=1)
    parser.add_argument("--end-page", type=int)
    parser.add_argument("--model", help="provider model (defaults: gpt-4o-mini; sonnet for Claude)")
    parser.add_argument(
        "--provider",
        choices=("openai", "codex-cli", "claude-cli"),
        default="openai",
        help="vision provider",
    )
    parser.add_argument(
        "--pdf-backend",
        choices=("pdfium", "pymupdf"),
        default="pdfium",
        help="PDF engine (default: permissively licensed PDFium)",
    )
    parser.add_argument("--api-key", help="OpenAI provider API key; prefer OPENAI_API_KEY")
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--text-threshold", type=float, default=80.0)
    parser.add_argument("--retries", type=int, default=3, help="transient vision request attempts")
    parser.add_argument("--carve-command", help="carve CLI that formats and verifies output")
    parser.add_argument("--dpi", type=int, default=180, help="vision raster DPI (72-400)")
    parser.add_argument("--max-pages", type=int, default=20, help="vision request safety limit")
    parser.add_argument("--cache-dir", type=Path, help="content-addressed response cache")
    parser.add_argument("--no-cache", action="store_true", help="bypass the configured cache")
    parser.add_argument("--assets-dir", type=Path, help="extract embedded raster assets")
    parser.add_argument("--max-input-mb", type=int, default=100, help="input-size safety limit")
    parser.add_argument("--review-html", type=Path, help="write an escaped local review report")
    parser.add_argument(
        "--correction-html", type=Path, help="write an offline interactive correction workspace"
    )
    parser.add_argument(
        "--source-pdf", type=Path, help="source PDF preview for --correction-html with --from-json"
    )
    parser.add_argument(
        "--annotate-confidence",
        action="store_true",
        help="emit provenance confidence as Carve comments",
    )
    parser.add_argument(
        "--correct",
        action="store_true",
        help="interactively correct uncertain blocks from --from-json input",
    )
    parser.add_argument(
        "--confidence-threshold",
        type=_unit_interval,
        default=0.85,
        help="queue confidence below this value for --correct (default: 0.85)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.source_pdf and not args.correction_html:
            raise ValueError("--source-pdf requires --correction-html")
        if args.source_pdf:
            validate_source_pdf(args.source_pdf)
        if args.from_json:
            result = convert_json(
                args.input,
                None if args.correct else args.carve_command,
                confidence_annotations=args.annotate_confidence,
            )
            if args.correct:
                document = correct_interactively(
                    result.document,
                    input_stream=sys.stdin,
                    output_stream=sys.stderr,
                    threshold=args.confidence_threshold,
                )
                result = convert_document(
                    document,
                    carve_command=args.carve_command,
                    confidence_annotations=args.annotate_confidence,
                )
        else:
            if args.correct:
                raise ValueError("--correct requires --from-json")
            result = convert(
                args.input,
                ConversionOptions(
                    mode=args.mode,
                    start_page=args.start_page,
                    end_page=args.end_page,
                    model=args.model,
                    api_key=args.api_key,
                    base_url=args.base_url,
                    text_threshold=args.text_threshold,
                    retries=args.retries,
                    carve_command=args.carve_command,
                    dpi=args.dpi,
                    max_pages=args.max_pages,
                    cache_dir=args.cache_dir,
                    use_cache=not args.no_cache,
                    assets_dir=args.assets_dir,
                    max_input_mb=args.max_input_mb,
                    provider=args.provider,
                    pdf_backend=args.pdf_backend,
                    confidence_annotations=args.annotate_confidence,
                    output_dir=args.output.parent if args.output else Path(),
                ),
            )
        if args.save_json:
            args.save_json.write_text(
                json.dumps(document_to_json(result.document), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if args.output:
            args.output.write_text(result.source, encoding="utf-8", newline="")
        else:
            buffer = getattr(sys.stdout, "buffer", None)
            if buffer is None:
                sys.stdout.write(result.source)
            else:
                # Write the validated bytes: no CRLF, no locale code page.
                sys.stdout.flush()
                buffer.write(result.source.encode("utf-8"))
                buffer.flush()
        if args.review_html:
            write_review(
                args.review_html,
                source=result.source,
                document=result.document,
                input_name=args.input.name,
            )
        if args.correction_html:
            source_pdf = args.source_pdf
            if source_pdf is None and not args.from_json and args.input.suffix.lower() == ".pdf":
                source_pdf = args.input
            write_correction_workspace(
                args.correction_html,
                document=result.document,
                input_name=args.input.name,
                source_pdf=source_pdf,
            )
        print(
            f"pdf-to-carve: mode={result.mode}, blocks={len(result.document.blocks)}",
            file=sys.stderr,
        )
        for diagnostic in result.diagnostics:
            print(f"pdf-to-carve: {diagnostic}", file=sys.stderr)
        for warning in result.warnings:
            print(f"pdf-to-carve: warning: {warning}", file=sys.stderr)
        return 2 if result.diagnostics else 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"pdf-to-carve: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
