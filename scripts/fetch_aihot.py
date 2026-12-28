#!/usr/bin/env python3
"""Fetch AI HOT daily reports from the v1 API and write legacy-schema JSON files."""

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API_BASE = "https://aihot.news/api/v1"
REPO = os.environ.get("GITHUB_REPOSITORY") or "yfrua/KindleNoodle"
UA = "kindle-clock/1.0 (+https://github.com/%s)" % REPO
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
DAILY_PATH = os.path.join(DATA_DIR, "daily.json")
INDEX_PATH = os.path.join(DATA_DIR, "dailies-index.json")


def fetch_json(url, retries=5, retry_delay=3.0, timeout=12):
    """Fetch JSON over HTTP(S) with gzip compression and retries."""
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    last_err = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers)
        wait = retry_delay
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last_err = e
            retry_after = e.headers.get("Retry-After") if e.headers else None
            if retry_after and retry_after.strip().isdigit():
                val = int(retry_after.strip())
                if 0 < val <= 30:
                    wait = val
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = e

        if attempt < retries:
            print(
                "WARN: fetch attempt %d/%d failed for %s (%s); retrying in %.1fs"
                % (attempt, retries, url, last_err, wait),
                file=sys.stderr,
            )
            time.sleep(wait)

    raise last_err


def map_attr(attr, fallback_url=""):
    """Normalize an attribution object to the legacy {source, canonical} shape."""
    attr = attr or {}
    return {
        "source": attr.get("name") or attr.get("source") or "AIHOT",
        "canonical": attr.get("url") or attr.get("canonical") or fallback_url,
    }


def normalize_report(payload):
    """Convert an AIHOT v1 report payload to the flat legacy schema read by index.html."""
    r = payload["report"] if isinstance(payload, dict) and "report" in payload else payload
    dt = r.get("date") or ""
    if not DATE_RE.match(dt):
        raise ValueError("Invalid report date: %r" % (dt,))

    report_url = (r.get("links") or {}).get("aihot") or "https://aihot.news/daily/%s" % dt

    sections = []
    for sec in r.get("sections") or []:
        items = []
        for it in sec.get("items") or []:
            links = it.get("links") or {}
            source = it.get("source") or {}
            permalink = links.get("aihot") or it.get("permalink") or ""
            items.append(
                {
                    "title": it.get("title") or "",
                    "summary": it.get("summary") or "",
                    "sourceUrl": links.get("original") or it.get("sourceUrl") or "",
                    "sourceName": source.get("name") or it.get("sourceName") or "",
                    "permalink": permalink,
                    "attribution": map_attr(it.get("attribution"), permalink),
                }
            )
        sections.append({"label": sec.get("label") or "", "items": items})

    flashes = []
    for fl in r.get("flashes") or []:
        links = fl.get("links") or {}
        source = fl.get("source") or {}
        permalink = links.get("aihot") or fl.get("permalink") or ""
        entry = {
            "title": fl.get("title") or "",
            "sourceName": source.get("name") or fl.get("sourceName") or "",
            "sourceUrl": links.get("original") or fl.get("sourceUrl") or "",
        }
        published_at = fl.get("publishedAt")
        if published_at:
            entry["publishedAt"] = published_at
        entry["permalink"] = permalink
        entry["attribution"] = map_attr(fl.get("attribution"), permalink)
        flashes.append(entry)

    lead_in = r.get("lead") or {}
    lead = {
        "title": lead_in.get("title") or "",
        "leadParagraph": lead_in.get("leadParagraph") or "",
    }

    return {
        "date": dt,
        "attribution": map_attr(r.get("attribution"), report_url),
        "generatedAt": r.get("generatedAt") or "",
        "windowStart": r.get("windowStart") or "",
        "windowEnd": r.get("windowEnd") or "",
        "lead": lead,
        "sections": sections,
        "flashes": flashes,
    }


def normalize_index(payload, limit=30):
    """Convert an AIHOT v1 dailies list payload to the legacy dailies-index.json shape."""
    items = []
    for it in (payload.get("items") or []):
        dt = it.get("date") or ""
        if not DATE_RE.match(dt):
            continue
        fallback_url = (it.get("links") or {}).get("aihot") or "https://aihot.news/daily/%s" % dt
        items.append(
            {
                "date": dt,
                "attribution": map_attr(it.get("attribution"), fallback_url),
                "generatedAt": it.get("generatedAt") or "",
                "leadTitle": it.get("leadTitle") or "",
                "leadParagraph": it.get("leadParagraph") or "",
            }
        )
        if len(items) >= limit:
            break
    return {"count": len(items), "items": items}


def write_json_atomic(path, obj):
    """Write single-line UTF-8 JSON (no trailing newline) atomically."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def main():
    parser = argparse.ArgumentParser(description="Fetch AI HOT daily reports from v1 API.")
    parser.add_argument(
        "--index-limit",
        type=int,
        default=30,
        help="Number of entries to store in data/dailies-index.json (default: 30)",
    )
    parser.add_argument(
        "--backfill-limit",
        type=int,
        default=0,
        help="Optional larger limit used to discover missing archive dates (default: 0)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.25,
        help="Delay in seconds between backfill requests (default: 0.25)",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Exit non-zero if fetching latest report or index fails",
    )
    args = parser.parse_args()

    # 1. Fetch latest report
    try:
        latest_payload = fetch_json("%s/dailies/latest" % API_BASE)
        latest = normalize_report(latest_payload)
    except Exception as e:
        print("WARN: failed to fetch latest daily report: %s" % e, file=sys.stderr)
        if args.fail_on_error:
            return 1
        return 0

    latest_date = latest["date"]
    write_json_atomic(DAILY_PATH, latest)
    write_json_atomic(os.path.join(ARCHIVE_DIR, "%s.json" % latest_date), latest)
    print("Updated %s and %s" % (DAILY_PATH, os.path.join(ARCHIVE_DIR, "%s.json" % latest_date)))

    # 2. Fetch dailies index
    fetch_limit = max(args.index_limit, args.backfill_limit)
    try:
        idx_payload = fetch_json("%s/dailies?limit=%d" % (API_BASE, fetch_limit))
        index_obj = normalize_index(idx_payload, limit=args.index_limit)
    except Exception as e:
        print("WARN: failed to fetch dailies index: %s" % e, file=sys.stderr)
        if args.fail_on_error:
            return 1
        return 0

    # 3. Write dailies-index.json (sliced to --index-limit)
    write_json_atomic(INDEX_PATH, index_obj)
    print("Updated %s (%d items)" % (INDEX_PATH, index_obj["count"]))

    # 4. Auto-backfill missing archive dates (oldest to newest)
    dates = sorted(
        {
            it.get("date")
            for it in (idx_payload.get("items") or [])
            if isinstance(it.get("date"), str) and DATE_RE.match(it["date"])
        }
    )

    backfilled = 0
    skipped_existing = 0
    failed = 0
    fetched_any = False

    for dt in dates:
        archive_path = os.path.join(ARCHIVE_DIR, "%s.json" % dt)
        if os.path.exists(archive_path):
            skipped_existing += 1
            continue
        if fetched_any and args.delay > 0:
            time.sleep(args.delay)
        fetched_any = True
        try:
            payload = fetch_json("%s/dailies/%s" % (API_BASE, dt))
            report = normalize_report(payload)
            write_json_atomic(archive_path, report)
            print("BACKFILLED %s" % dt)
            backfilled += 1
        except Exception as e:
            print("FAILED %s: %s" % (dt, e), file=sys.stderr)
            failed += 1

    print(
        "Summary: backfilled=%d skipped_existing=%d failed=%d"
        % (backfilled, skipped_existing, failed)
    )
    if args.fail_on_error and failed > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
