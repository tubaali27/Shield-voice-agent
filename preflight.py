#!/usr/bin/env python3
"""
CallRail pre-flight checks for the Shield Funding voice agent project.

Runs three checks before any bulk extraction:
  1. AUTH      - does the key work, is company scoping right, any rate-limit headers
  2. TRANSCRIPT- does `transcription` return text or null (the plan-gate check)
  3. RECON     - how many calls exist, landing page spread, lead_status values

Zero dependencies - standard library only. No pip install needed.

Usage:
    python preflight.py
    python preflight.py --pages 5      # sample more calls for the recon
    python preflight.py --burst        # also probe the per-minute rate limit
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

BASE = "https://api.callrail.com/v3"


# ---------------------------------------------------------------- env loading

def load_env(path=".env"):
    """Read KEY=VALUE lines from .env into os.environ (does not overwrite)."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def require(name):
    val = os.environ.get(name)
    if not val:
        sys.exit(f"ERROR: {name} is not set. Add it to your .env file.")
    return val


# ------------------------------------------------------------------ api layer

def api_get(key, path, params=None):
    """GET a CallRail endpoint. Returns (status, headers_dict, parsed_json_or_text)."""
    url = f"{BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f'Token token="{key}"',
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
            headers = dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        status = e.code
        headers = dict(e.headers)
    except urllib.error.URLError as e:
        return 0, {}, f"NETWORK ERROR: {e.reason}"

    try:
        return status, headers, json.loads(raw)
    except json.JSONDecodeError:
        return status, headers, raw


def rule(title):
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


# ------------------------------------------------------------------- check 1

def check_auth(key, account, company):
    rule("CHECK 1 - AUTH + RATE LIMIT HEADERS")

    status, headers, body = api_get(
        key, f"/a/{account}/calls.json", {"company_id": company, "per_page": 1}
    )

    print(f"HTTP status: {status}")

    if status == 401:
        print("FAIL - key rejected. Wrong key, or wrong account id.")
        return False
    if status == 403:
        print("FAIL - authenticated but forbidden. Key may be scoped to another company.")
        return False
    if status != 200:
        print(f"FAIL - unexpected status. Body: {str(body)[:400]}")
        return False

    total = body.get("total_records") if isinstance(body, dict) else None
    print(f"OK - key works. total_records visible to this key: {total}")

    if total == 0:
        print("WARNING - zero calls returned. Company id may be wrong for this account.")

    interesting = [
        (k, v) for k, v in headers.items()
        if any(t in k.lower() for t in ("rate", "limit", "remaining", "retry", "quota"))
    ]
    if interesting:
        print("\nRate-limit headers found:")
        for k, v in interesting:
            print(f"  {k}: {v}")
        print("  -> use these to throttle reactively instead of guessing")
    else:
        print("\nNo rate-limit headers exposed.")
        print("  -> pace defensively: ~1 request every 4 seconds (~900/hour)")

    return True


# ------------------------------------------------------------------- check 2

def check_transcripts(key, account, company):
    rule("CHECK 2 - TRANSCRIPT AVAILABILITY (the fork in the road)")

    fields = "transcription,call_summary,landing_page_url,recording,lead_status,tags,duration"
    status, _, body = api_get(
        key,
        f"/a/{account}/calls.json",
        {"company_id": company, "per_page": 5, "fields": fields},
    )

    if status != 200 or not isinstance(body, dict):
        print(f"FAIL - status {status}: {str(body)[:400]}")
        return None

    calls = body.get("calls", [])
    if not calls:
        print("No calls returned - cannot determine transcript status.")
        return None

    # Confirm the landing page field name - the plan assumes landing_page_url
    sample = calls[0]
    lp_field = None
    for candidate in ("landing_page_url", "landing_page"):
        if candidate in sample:
            lp_field = candidate
            break
    print(f"Landing page field present in response: {lp_field or 'NEITHER - check field name'}")

    any_transcript = False
    print(f"\nSampled {len(calls)} calls:")
    for c in calls:
        t = c.get("transcription")
        has_t = bool(t)
        any_transcript = any_transcript or has_t
        print(
            f"  id={c.get('id')}  dur={c.get('duration')}s  "
            f"status={c.get('lead_status')}  transcript={'YES' if has_t else 'null'}  "
            f"recording={'yes' if c.get('recording') else 'no'}"
        )

    print()
    if any_transcript:
        print("RESULT: transcripts ARE available over the API.")
        print("  -> free path. Note: `conversational_transcript` (the diarized one)")
        print("     is only on the single-call endpoint, so the puller needs a")
        print("     per-call second request to /calls/{id}.json")
    else:
        print("RESULT: transcription came back null on every sampled call.")
        print("  -> API transcript access is gated. Do NOT buy the upgrade.")
        print("     Download the MP3s and run Deepgram (~$5 for the whole corpus).")

    return any_transcript


# ------------------------------------------------------------------- check 3

def check_corpus(key, account, company, pages):
    rule("CHECK 3 - RECON: IS THERE A CORPUS WORTH MINING?")

    # 25-month retention window
    end = date.today()
    start = end - timedelta(days=int(25 * 30.44))

    fields = "landing_page_url,lead_status,duration,direction,answered"
    collected = []
    total = None

    for page in range(1, pages + 1):
        status, _, body = api_get(
            key,
            f"/a/{account}/calls.json",
            {
                "company_id": company,
                "per_page": 250,
                "page": page,
                "fields": fields,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            },
        )
        if status != 200 or not isinstance(body, dict):
            print(f"page {page}: FAIL status {status} - {str(body)[:300]}")
            break

        if total is None:
            total = body.get("total_records")

        batch = body.get("calls", [])
        collected.extend(batch)
        print(f"page {page}: fetched {len(batch)} calls")
        if len(batch) < 250:
            break
        time.sleep(4)  # stay well inside the hourly budget

    if not collected:
        print("No calls collected.")
        return

    print(f"\nTotal calls in account/company (last 25 months): {total}")
    print(f"Sampled for this recon: {len(collected)} (most recent first)")

    # landing pages
    lp_key = "landing_page_url" if "landing_page_url" in collected[0] else "landing_page"
    pages_counter = Counter((c.get(lp_key) or "(none)") for c in collected)
    print("\nTop landing pages in sample:")
    for url, n in pages_counter.most_common(10):
        print(f"  {n:>5}  {str(url)[:90]}")

    abby = [c for c in collected if "new-abby-connect" in str(c.get(lp_key) or "")]
    print(f"\nCalls matching 'new-abby-connect': {len(abby)} of {len(collected)} sampled")

    # lead_status values
    print("\nlead_status values in sample:")
    for st, n in Counter(str(c.get("lead_status")) for c in collected).most_common():
        print(f"  {n:>5}  {st}")

    # quality filter preview on the abby subset
    if abby:
        usable = [
            c for c in abby
            if c.get("direction") == "inbound"
            and c.get("answered")
            and (c.get("duration") or 0) > 60
        ]
        print(f"\nAbby Connect calls passing quality filter (inbound/answered/>60s): {len(usable)}")
        good = [c for c in usable if c.get("lead_status") == "good_lead"]
        print(f"  of which lead_status == 'good_lead': {len(good)}")
        print("\n  Plan target: >=100 usable, >=40 converted.")
        if len(usable) < 100:
            print("  -> below target in this sample. Increase --pages, or widen the")
            print("     date range, before lowering the quality bar.")
    else:
        print("\nNo Abby Connect calls in this sample. Check the exact landing page")
        print("string above - it may differ from 'new-abby-connect'.")


# ------------------------------------------------------------------- optional

def burst_probe(key, account, company, n=30):
    rule(f"OPTIONAL - BURST PROBE ({n} rapid requests)")
    codes = Counter()
    for i in range(1, n + 1):
        status, _, _ = api_get(
            key, f"/a/{account}/calls.json", {"company_id": company, "per_page": 1}
        )
        codes[status] += 1
        if status == 429:
            print(f"  429 at request {i} - burst ceiling is below {n}/min")
            break
    print(f"  results: {dict(codes)}")
    if 429 not in codes:
        print(f"  no throttling at {n} rapid requests - any sane pace is fine")


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=2, help="pages of 250 to sample in recon")
    ap.add_argument("--burst", action="store_true", help="also run the burst probe")
    args = ap.parse_args()

    load_env()
    key = require("CALLRAIL_KEY")
    account = require("CALLRAIL_ACCOUNT")
    company = require("CALLRAIL_COMPANY")

    print(f"account={account}  company={company}  key={key[:12]}...")

    if not check_auth(key, account, company):
        sys.exit(1)

    check_transcripts(key, account, company)
    check_corpus(key, account, company, args.pages)

    if args.burst:
        burst_probe(key, account, company)

    rule("DONE")
    print("Paste this whole output back into the chat.")


if __name__ == "__main__":
    main()
