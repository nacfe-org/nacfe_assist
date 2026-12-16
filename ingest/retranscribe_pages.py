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


def merge_runs(runs, gap):
    """Join runs separated by at most `gap` pages, so nearby pages cost one request instead of several."""
    merged = []
    for start, end in runs:
        if merged and start - merged[-1][1] - 1 <= gap:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def split_long_runs(runs, max_pages):
    """Cap a request at max_pages: a long window is slow, and more likely to hit a 503 or a recitation block."""
    out = []
    for start, end in runs:
        while end - start + 1 > max_pages:
            out.append((start, start + max_pages - 1))
            start += max_pages
        out.append((start, end))
    return out


EXHAUSTED = set()  # models whose per-day cap ran out during this process; not tried again


def transcribe_run(client, models, source_id, start, end, total, reader, base_prompt, idx):
    """One request for pages start-end. Tries each model in turn; a model whose per-day cap is used up is skipped."""
    prompt = ip.build_prompt(base_prompt, start, end, total, True)
    last = None
    for model in models:
        if model in EXHAUSTED:
            continue
        try:
            response = ip.call_gemini(client, model, prompt, ip.extract_window_bytes(reader, start, end))
        except ip.DailyQuotaExceeded as e:
            print(f"  {e}; trying the next model", flush=True)
            EXHAUSTED.add(model)
            last = e
            continue
        except Exception as e:  # noqa: BLE001
            if "404" in str(e) and "NOT_FOUND" in str(e):  # a model that is retired or not offered to this key
                print(f"  {model} is not available ({str(e)[:90]}); trying the next model", flush=True)
                EXHAUSTED.add(model)
                continue
            raise
        ip.log_call(source_id, start, end, model, response.usage_metadata, idx)
        return model, response
    raise last or ip.DailyQuotaExceeded('no model available')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf_path")
    ap.add_argument("--id", required=True, dest="source_id")
    ap.add_argument("--pages", required=True, help="PDF page numbers to redo, e.g. 2,3,8-16")
    ap.add_argument("--model", default=ip.DEFAULT_MODEL,
                    help="model to use; give several, comma-separated, to fall back in order when one hits its daily cap")
    ap.add_argument("--merge-gap", type=int, default=0,
                    help="send pages that are at most this far apart as one request (the pages in between are "
                         "transcribed but NOT replaced); saves requests on a free tier with a daily cap")
    ap.add_argument("--max-pages", type=int, default=12, help="most pages per request (default 12)")
    args = ap.parse_args()
    models = [m.strip() for m in args.model.split(",") if m.strip()]

    load_dotenv(find_dotenv(usecwd=True))
    api_key = os.getenv("GEMINI_INGEST_API") or os.getenv("GEMINI_API")
    if not api_key:
        sys.exit("Neither GEMINI_INGEST_API nor GEMINI_API is set (checked environment and .env).")

    md_path = ip.SOURCES_DIR / f"{args.source_id}.md"
    if not md_path.exists():
        sys.exit(f"{md_path} does not exist -- ingest the report first.")

    def read_blocks():
        """The document as an ordered LIST of (page number, text). A list, not a dict: some documents carry the same
        page number twice (overlapping ingest windows), and keying by page number would silently overwrite one copy."""
        return [(n, t) for n, _u, t in ip.split_into_page_blocks(md_path.read_text())]

    def body_of(text):
        return ip.PAGE_ANCHOR_RE.sub("", text, count=1).strip()

    def replace_page(blocks, page, new_text):
        """Replace a page only if EVERY block carrying its number is a stub; drop the extra stub copies. Returns False
        (leaving the document alone) when some copy already holds real text -- that page was not really collapsed."""
        mine = [i for i, (n, _t) in enumerate(blocks) if n == page]
        if not mine or any(len(body_of(blocks[i][1])) >= 200 for i in mine):
            return False
        blocks[mine[0]] = (page, new_text)
        for i in reversed(mine[1:]):
            del blocks[i]
        return True

    existing = dict(read_blocks())
    reader = PdfReader(args.pdf_path)
    total = len(reader.pages)
    wanted = parse_pages(args.pages)
    bad = [p for p in wanted if p < 1 or p > total or p not in existing]
    if bad:
        sys.exit(f"pages not in the PDF ({total} pages) or not in {md_path.name}: {bad}")

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=ip.REQUEST_TIMEOUT_MS))
    base_prompt = ip.PROMPT_PATH.read_text()
    wanted_set = set(wanted)
    n_replaced, still_short, gave_up = 0, [], []
    queue = split_long_runs(merge_runs(contiguous_runs(wanted), args.merge_gap), args.max_pages)
    idx = 0
    while queue:
        start, end = queue.pop(0)
        idx += 1
        print(f"re-transcribing pages {start}-{end} ...", flush=True)
        try:
            model, response = transcribe_run(client, models, args.source_id, start, end, total, reader, base_prompt, idx)
        except ip.DailyQuotaExceeded:
            print(f"DAILY CAP: every model in {models} is out of requests for today. {n_replaced} pages replaced so far "
                  f"(saved); run the same command again after the cap resets.", flush=True)
            sys.exit(3)
        except ValueError as e:  # e.g. an empty response (a safety / recitation block) after every retry
            if end > start:
                mid = (start + end) // 2
                print(f"  {e}; retrying as {start}-{mid} and {mid + 1}-{end}", flush=True)
                queue[0:0] = [(start, mid), (mid + 1, end)]
            else:
                print(f"  page {start} could not be transcribed ({e}); left unchanged.", flush=True)
                gave_up.append(start)
            continue
        blocks = ip.split_into_page_blocks(response.text)
        if len(blocks) != end - start + 1:
            if end > start:  # smaller windows come back with the right number of pages far more reliably
                mid = (start + end) // 2
                print(f"  expected {end - start + 1} pages back, got {len(blocks)}; retrying as {start}-{mid} and {mid + 1}-{end}", flush=True)
                queue[0:0] = [(start, mid), (mid + 1, end)]
            else:
                print(f"  page {start}: got {len(blocks)} pages back for 1; left unchanged.", flush=True)
                gave_up.append(start)
            continue
        # Save after every request, so a failure later does not lose what was already paid for.
        blocks_now = read_blocks()
        for offset, (_n, _u, text) in enumerate(blocks):
            page = start + offset
            if page not in wanted_set:
                continue
            body = body_of(text)
            new = f"<!-- page: {page} -->\n\n{body}"
            old_len = sum(len(body_of(t)) for n, t in blocks_now if n == page)
            if replace_page(blocks_now, page, new):
                print(f"  page {page:3d}: {old_len:5d} chars -> {len(new):5d} chars  ({model})")
                n_replaced += 1
                if len(body) < MIN_FULL_PAGE_CHARS:
                    still_short.append(page)
            else:
                print(f"  page {page:3d}: already has text in the document; left alone")
        md_path.write_text("\n\n".join(t for _n, t in blocks_now) + "\n")
    print(f"wrote {md_path} ({n_replaced} pages replaced)")
    if gave_up:
        print(f"GAVE UP on pages {gave_up}: left unchanged (blocked by the model, or it kept returning the wrong number of pages).")
    if still_short:
        print(f"WARNING: still very short after re-transcription (really boilerplate, or the model collapsed them again): {still_short}")


if __name__ == "__main__":
    main()
