#!/usr/bin/env python3
"""Re-transcribe specific pages of an already-ingested PDF and splice them into its markdown.

Why: ingest_pdf.py's rule 6 collapses boilerplate pages (cover, contents, acknowledgements...) to one
line, and the model sometimes stretches that to real content -- an abstract, a participants list, a whole
executive summary. check_source.py flags such pages; this redoes just those pages, with the current
transcribe_page.txt (whose rule 6 now says exactly what may be collapsed), and replaces their stubs in
corpus/sources/<id>.md. Every other page is left untouched.

Usage:
    python ingest/retranscribe_pages.py <report.pdf> --id <source-id> --pages 2,3,8-16 [--model M]

The new blocks are anchored by their position in the PDF (page N = Nth page of the file), which is how the
rest of the document is anchored when a page has no reliable printed number. Requires GEMINI_INGEST_API or
GEMINI_API (environment or .env), like ingest_pdf.py.
"""
import argparse
import os
import sys
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from google import genai
from google.genai import types
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest_pdf as ip  # noqa: E402

MIN_FULL_PAGE_CHARS = 150  # a replacement shorter than this is still a stub


def parse_pages(spec):
    pages = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            pages.update(range(int(a), int(b) + 1))
        else:
            pages.add(int(part))
    return sorted(pages)


def contiguous_runs(pages):
    runs, start, prev = [], None, None
    for p in pages:
        if start is None:
            start = prev = p
        elif p == prev + 1:
            prev = p
        else:
            runs.append((start, prev))
            start = prev = p
    if start is not None:
        runs.append((start, prev))
    return runs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf_path")
    ap.add_argument("--id", required=True, dest="source_id")
    ap.add_argument("--pages", required=True, help="PDF page numbers to redo, e.g. 2,3,8-16")
    ap.add_argument("--model", default=ip.DEFAULT_MODEL)
    args = ap.parse_args()

    load_dotenv(find_dotenv(usecwd=True))
    api_key = os.getenv("GEMINI_INGEST_API") or os.getenv("GEMINI_API")
    if not api_key:
        sys.exit("Neither GEMINI_INGEST_API nor GEMINI_API is set (checked environment and .env).")

    md_path = ip.SOURCES_DIR / f"{args.source_id}.md"
    if not md_path.exists():
        sys.exit(f"{md_path} does not exist -- ingest the report first.")
    existing = {}
    order = []
    for page_num, _unnumbered, text in ip.split_into_page_blocks(md_path.read_text()):
        existing[page_num] = text
        order.append(page_num)

    reader = PdfReader(args.pdf_path)
    total = len(reader.pages)
    wanted = parse_pages(args.pages)
    bad = [p for p in wanted if p < 1 or p > total or p not in existing]
    if bad:
        sys.exit(f"pages not in the PDF ({total} pages) or not in {md_path.name}: {bad}")

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=ip.REQUEST_TIMEOUT_MS))
    base_prompt = ip.PROMPT_PATH.read_text()
    replaced, still_short = {}, []
    for idx, (start, end) in enumerate(contiguous_runs(wanted)):
        print(f"re-transcribing pages {start}-{end} with {args.model} ...", flush=True)
        prompt = ip.build_prompt(base_prompt, start, end, total, True)
        response = ip.call_gemini(client, args.model, prompt, ip.extract_window_bytes(reader, start, end))
        ip.log_call(args.source_id, start, end, args.model, response.usage_metadata, idx)
        blocks = ip.split_into_page_blocks(response.text)
        if len(blocks) != end - start + 1:
            sys.exit(f"expected {end - start + 1} pages back for {start}-{end}, got {len(blocks)}; nothing was changed.")
        for offset, (_n, _u, text) in enumerate(blocks):
            page = start + offset
            body = ip.PAGE_ANCHOR_RE.sub("", text, count=1).strip()
            replaced[page] = f"<!-- page: {page} -->\n\n{body}"
            if len(body) < MIN_FULL_PAGE_CHARS:
                still_short.append(page)

    for page, text in replaced.items():
        print(f"  page {page:3d}: {len(existing[page]):5d} chars -> {len(text):5d} chars")
        existing[page] = text
    md_path.write_text("\n\n".join(existing[p] for p in order) + "\n")
    print(f"wrote {md_path} ({len(replaced)} pages replaced)")
    if still_short:
        print(f"WARNING: still very short after re-transcription (really boilerplate, or the model collapsed them again): {still_short}")


if __name__ == "__main__":
    main()
