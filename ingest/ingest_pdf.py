#!/usr/bin/env python3
"""Ingest a NACFE PDF report into corpus/sources/<id>.md.

Per SPEC.md 2.1: send the whole PDF to Gemini in one call under ~60 pages;
above that, use 40-page windows with 2 pages of overlap so tables and figures
that straddle a window boundary still get full context in at least one call.

Usage:
    python ingest_pdf.py <path/to/report.pdf> --id <source-id>

Requires GEMINI_API set in the environment or in a .env file discoverable
from the current working directory (see python-dotenv's find_dotenv).
"""
import argparse
import json
import os
import hashlib
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from google import genai
from google.genai import types
from pypdf import PdfReader, PdfWriter

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "transcribe_page.txt"
SOURCES_DIR = REPO_ROOT / "corpus" / "sources"
LOG_PATH = Path(__file__).resolve().parent / "ingest_log.jsonl"

DEFAULT_MODEL = "gemini-3.5-flash-lite"
SINGLE_CALL_PAGE_LIMIT = 60
# Without an explicit timeout, a stalled connection hangs forever instead of raising --
# silently, with no retry, no error, nothing in the logs. Confirmed in practice: one call
# hung for ~2 real days before being noticed and killed by hand. 300s bounds the worst case
# to something a retry loop can see; 180s turned out too tight for at least two genuinely
# dense 40-page windows, which hit ReadTimeout on all 6 retries in a row rather than the
# transient network blips the retry loop is meant to absorb.
REQUEST_TIMEOUT_MS = 300_000
WINDOW_SIZE = 40
WINDOW_OVERLAP = 2

PAGE_ANCHOR_RE = re.compile(r"<!--\s*page:\s*(\d+)\s*(\(unnumbered\))?\s*-->")


def page_windows(total_pages, window_size=WINDOW_SIZE, overlap=WINDOW_OVERLAP):
    """Yield (start, end) 1-indexed inclusive page ranges covering the document."""
    if total_pages <= SINGLE_CALL_PAGE_LIMIT:
        yield (1, total_pages)
        return
    start = 1
    while True:
        end = min(start + window_size - 1, total_pages)
        yield (start, end)
        if end == total_pages:
            return
        start = end - overlap + 1


def extract_window_bytes(reader, start, end):
    """Return PDF bytes for 1-indexed inclusive page range [start, end]."""
    writer = PdfWriter()
    for i in range(start - 1, end):
        writer.add_page(reader.pages[i])
    from io import BytesIO

    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def build_prompt(base_prompt, start, end, total_pages, windowed):
    if not windowed:
        return base_prompt
    return (
        base_prompt
        + f"\n\nThis is a partial excerpt of a larger {total_pages}-page document. "
        f"It contains pages {start} through {end} of that document. If a page has no "
        f"printed page number, use its position in the *full* document (i.e. starting "
        f"the count for this excerpt's first page at {start}), not its position within "
        f"this excerpt."
    )


RETRY_DELAY_RE = re.compile(r"'retryDelay':\s*'(\d+)s'")
RATE_LIMIT_MAX_WAIT = 65  # free-tier quotas are per-minute; don't wait past that pointlessly


class DailyQuotaExceeded(Exception):
    """The model's per-day request cap is used up. Waiting does not help (and every retry counts against the
    cap), so callers should stop or switch to another model."""


DAILY_QUOTA_RE = re.compile(r"per.?day|PerDay", re.IGNORECASE)


def call_gemini(client, model, prompt, pdf_bytes, retries=6):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            response = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
                    prompt,
                ],
            )
            if response.text is None:
                # Empty response (no exception raised) -- usually a safety-filter block on
                # this specific page range, not a transient network issue. Confirmed in
                # practice: a hydrogen-tank-storage page range tripped this. Surface the
                # finish_reason so it's diagnosable, and retry -- a different window
                # boundary or a retried call sometimes gets through.
                finish_reason = None
                if response.candidates:
                    finish_reason = getattr(response.candidates[0], "finish_reason", None)
                raise ValueError(f"empty response from model (finish_reason={finish_reason})")
            return response
        except Exception as e:  # noqa: BLE001 - real network/API errors, log and retry
            last_err = e
            is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e)
            if is_rate_limit and DAILY_QUOTA_RE.search(str(e)):
                raise DailyQuotaExceeded(f"{model}: daily request cap reached") from e
            m = RETRY_DELAY_RE.search(str(e))
            if m:
                wait = min(int(m.group(1)) + 2, RATE_LIMIT_MAX_WAIT)
            elif is_rate_limit:
                wait = min(15 * attempt, RATE_LIMIT_MAX_WAIT)
            else:
                wait = min(2 ** attempt, 30)
            reason = "rate limit" if is_rate_limit else "error"
            print(f"  {reason} (attempt {attempt}/{retries}): {e}. Waiting {wait}s...", file=sys.stderr)
            time.sleep(wait)
    raise last_err


def split_into_page_blocks(md_text):
    """Split transcribed markdown into (page_num, unnumbered, block_text) tuples."""
    matches = list(PAGE_ANCHOR_RE.finditer(md_text))
    blocks = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(md_text)
        page_num = int(m.group(1))
        unnumbered = bool(m.group(2))
        blocks.append((page_num, unnumbered, md_text[start:end].strip()))
    return blocks


def log_call(source_id, start, end, model, usage, window_idx):
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source_id": source_id,
        "window": window_idx,
        "pages": f"{start}-{end}",
        "model": model,
        "prompt_tokens": getattr(usage, "prompt_token_count", None),
        "output_tokens": getattr(usage, "candidates_token_count", None),
        "total_tokens": getattr(usage, "total_token_count", None),
    }
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def ingest(pdf_path, source_id, model, published=None, force=False, window_size=WINDOW_SIZE):
    pdf_path = Path(pdf_path)
    out_path = SOURCES_DIR / f"{source_id}.md"
    if out_path.exists() and not force:
        print(f"{out_path} already exists. Pass --force to overwrite.", file=sys.stderr)
        sys.exit(1)

    api_key = os.getenv("GEMINI_INGEST_API") or os.getenv("GEMINI_API")
    if not api_key:
        print("Neither GEMINI_INGEST_API nor GEMINI_API is set (checked environment and .env).", file=sys.stderr)
        sys.exit(1)

    base_prompt = PROMPT_PATH.read_text()
    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)
    windowed = total_pages > SINGLE_CALL_PAGE_LIMIT

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))

    windows = list(page_windows(total_pages, window_size=window_size))
    print(f"{pdf_path.name}: {total_pages} pages -> {len(windows)} call(s), model={model}")

    # Finished windows are kept on disk (outside the repo) so a run that dies part-way -- Google's
    # "503 high demand" can outlast every retry -- resumes with the windows it still needs instead of
    # paying for the finished ones again. The key includes the PDF's hash, the model and the window
    # bounds, so a changed PDF, model or window size never reuses a stale result. Deleted on success.
    pdf_hash = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:12]
    cache_dir = Path(tempfile.gettempdir()) / "nacfe_assist_ingest_cache" / f"{source_id}-{pdf_hash}"
    cache_dir.mkdir(parents=True, exist_ok=True)

    all_window_blocks = []
    call_log = []
    for idx, (start, end) in enumerate(windows):
        print(f"  window {idx + 1}/{len(windows)}: pages {start}-{end}")
        cache_file = cache_dir / f"{model}_{start}-{end}_of{total_pages}.txt"
        if cache_file.exists():
            print("    (reused from an earlier attempt)")
            all_window_blocks.append(split_into_page_blocks(cache_file.read_text()))
            continue
        pdf_bytes = extract_window_bytes(reader, start, end)
        prompt = build_prompt(base_prompt, start, end, total_pages, windowed)
        response = call_gemini(client, model, prompt, pdf_bytes)
        entry = log_call(source_id, start, end, model, response.usage_metadata, idx)
        call_log.append(entry)
        print(f"    tokens: prompt={entry['prompt_tokens']} output={entry['output_tokens']} total={entry['total_tokens']}")
        cache_file.write_text(response.text)
        all_window_blocks.append(split_into_page_blocks(response.text))

    merged = {}
    order = []
    overwritten = 0
    for window_idx, blocks in enumerate(all_window_blocks):
        for page_num, unnumbered, text in blocks:
            key = page_num if not unnumbered else f"u{window_idx}_{page_num}"
            if key in merged:
                overwritten += 1
            else:
                order.append(key)
            merged[key] = text  # later window's version wins on overlap

    final_md = "\n\n".join(merged[k] for k in order) + "\n"

    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_md)
    for f in cache_dir.glob("*.txt"):  # finished: the saved windows are no longer needed
        f.unlink()
    cache_dir.rmdir()

    total_tokens = sum(e["total_tokens"] or 0 for e in call_log)
    print(f"  wrote {out_path} ({len(order)} pages, {overwritten} overlap pages resolved, {total_tokens} total tokens)")
    return out_path, call_log


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf_path", help="Path to the source PDF")
    parser.add_argument("--id", required=True, dest="source_id", help="Source id, e.g. run-on-less-messy-middle-blueprint-2025")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--force", action="store_true", help="Overwrite existing corpus/sources/<id>.md")
    parser.add_argument(
        "--window-size",
        type=int,
        default=WINDOW_SIZE,
        help=(
            f"Pages per call for docs over {SINGLE_CALL_PAGE_LIMIT} pages (default {WINDOW_SIZE}). "
            "Lower this to work around a persistent recitation block on one window -- a smaller "
            "window changes what content lands together in a single output pass."
        ),
    )
    args = parser.parse_args()

    load_dotenv(find_dotenv(usecwd=True))
    ingest(args.pdf_path, args.source_id, args.model, force=args.force, window_size=args.window_size)


if __name__ == "__main__":
    main()
