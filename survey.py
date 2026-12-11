#!/usr/bin/env python3
"""
CallRail corpus survey - Shield Funding voice agent project.

Pulls the FULL 25-month lightweight index (not a sample) and answers:
  1. Exactly how many calls exist per landing page
  2. How Abby Connect calls are distributed over time
  3. Whether `tags` can serve as a label source now that lead_status is empty
  4. What fields the single-call endpoint actually returns (label hunting)

Saves the index to data/raw/index.json so this never needs re-running.

Zero dependencies. Reactive throttling off CallRail's rate-limit headers.

Usage:
    python survey.py
    python survey.py --months 25
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

BASE = "https://api.callrail.com/v3"
INDEX_FIELDS = (
    "landing_page_url,lead_status,duration,direction,answered,"
    "tags,start_time,call_type,source,customer_phone_number"
)


# ---------------------------------------------------------------- env loading

def load_env(path=".env"):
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
        sys.exit(f"ERROR: {name} not set in .env")
    return val


# ------------------------------------------------------------------ api layer

class Client:
    """CallRail client that throttles off the rate-limit headers."""

    def __init__(self, key, account):
        self.key = key
        self.account = account
        self.hourly_used = 0
        self.hourly_allowed = 1000

    def get(self, path, params=None):
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)

        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f'Token token="{self.key}"',
                "Accept": "application/json",
            },
        )

        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    self._read_limits(resp.headers)
                    body = json.loads(resp.read().decode("utf-8"))
                    self._pace()
                    return body
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", 60))
                    print(f"    429 - sleeping {wait}s")
                    time.sleep(wait)
                    continue
                raise SystemExit(
                    f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}"
                )
            except urllib.error.URLError as e:
                print(f"    network error ({e.reason}), retry {attempt + 1}/5")
                time.sleep(5 * (attempt + 1))

        raise SystemExit("giving up after 5 retries")

    def _read_limits(self, headers):
        for k, v in headers.items():
            kl = k.lower()
            if kl == "x-rate-limit-hourly-used":
                self.hourly_used = int(v)
            elif kl == "x-rate-limit-hourly-allowed":
                self.hourly_allowed = int(v)

    def _pace(self):
        """Slow down as the hourly budget fills. Cheap when we're nowhere near it."""
        frac = self.hourly_used / max(self.hourly_allowed, 1)
        if frac > 0.9:
            time.sleep(10)
        elif frac > 0.7:
            time.sleep(4)
        else:
            time.sleep(1.2)


# ------------------------------------------------------------------- the pull

def pull_index(client, company, months):
    end = date.today()
    start = end - timedelta(days=int(months * 30.44))

    out = Path("data/raw")
    out.mkdir(parents=True, exist_ok=True)
    dest = out / "index.json"

    calls, page = [], 1
    while True:
        body = client.get(
            f"/a/{client.account}/calls.json",
            {
                "company_id": company,
                "per_page": 250,
                "page": page,
                "fields": INDEX_FIELDS,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            },
        )
        batch = body.get("calls", [])
        calls.extend(batch)
        total = body.get("total_records")
        print(
            f"  page {page:>3}: +{len(batch):>3}  "
            f"({len(calls)}/{total})  hourly_used={client.hourly_used}"
        )
        if len(batch) < 250:
            break
        page += 1

    dest.write_text(json.dumps(calls, indent=2), encoding="utf-8")
    print(f"\n  saved {len(calls)} records -> {dest}")
    return calls


# -------------------------------------------------------------------- reports

def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def month_of(call):
    st = call.get("start_time") or ""
    return st[:7] if len(st) >= 7 else "unknown"


def report_landing_pages(calls):
    rule("LANDING PAGES - FULL CORPUS")
    counter = Counter((c.get("landing_page_url") or "(none)") for c in calls)
    print(f"{'calls':>7}  landing page")
    for url, n in counter.most_common(25):
        print(f"{n:>7}  {url[:88]}")

    # group the per-rep application pages together
    app_re = re.compile(r"secure-application", re.I)
    app_calls = [c for c in calls if app_re.search(c.get("landing_page_url") or "")]
    abby = [c for c in calls if "new-abby-connect" in (c.get("landing_page_url") or "")]
    print(f"\n  new-abby-connect total:        {len(abby)}")
    print(f"  secure-application-* total:    {len(app_calls)}")
    return abby, app_calls


def quality(calls):
    return [
        c for c in calls
        if c.get("direction") == "inbound"
        and c.get("answered")
        and (c.get("duration") or 0) > 60
    ]


def report_corpus(abby, app_calls):
    rule("CORPUS AFTER QUALITY FILTER (inbound / answered / >60s)")
    a, b = quality(abby), quality(app_calls)
    print(f"  new-abby-connect usable:     {len(a)}")
    print(f"  secure-application-* usable: {len(b)}")
    print(f"  combined if merged:          {len(a) + len(b)}")

    print("\n  Abby Connect usable calls per month:")
    per_month = Counter(month_of(c) for c in a)
    for m in sorted(per_month):
        print(f"    {m}  {'#' * min(per_month[m], 50)} {per_month[m]}")

    if len(a) >= 100:
        print("\n  -> Abby Connect alone clears the 100-call target.")
    elif len(a) + len(b) >= 100:
        print("\n  -> Abby Connect alone is short. Merging the application pages")
        print("     clears the target, but verify they are the same conversation")
        print("     shape first (listen to 3 of each).")
    else:
        print("\n  -> Short even merged. Options: drop the >60s bar to >45s, or")
        print("     include the other funding-intent pages above.")


def report_labels(calls, abby):
    rule("LABEL SOURCE HUNT")

    ls = Counter(str(c.get("lead_status")) for c in calls)
    print("  lead_status across full corpus:")
    for k, n in ls.most_common(10):
        print(f"    {n:>7}  {k}")

    tag_counter = Counter()
    tagged = 0
    for c in calls:
        tags = c.get("tags") or []
        names = [t.get("name") if isinstance(t, dict) else str(t) for t in tags]
        if names:
            tagged += 1
        tag_counter.update(names)

    print(f"\n  calls carrying at least one tag: {tagged} / {len(calls)}")
    if tag_counter:
        print("  most common tags:")
        for t, n in tag_counter.most_common(20):
            print(f"    {n:>7}  {t}")
        print("\n  -> if any tag encodes lead quality, that is your label column")
    else:
        print("  -> no tags in use either. Labels must be derived from transcripts")
        print("     (Claude reads each call: were all 7 fields captured? transfer?)")

    abby_tagged = sum(1 for c in abby if (c.get("tags") or []))
    print(f"\n  of the Abby Connect calls, tagged: {abby_tagged} / {len(abby)}")


def probe_detail(client, calls):
    rule("SINGLE-CALL ENDPOINT - WHAT FIELDS EXIST")

    target = next(
        (c for c in calls
         if "new-abby-connect" in (c.get("landing_page_url") or "")
         and (c.get("duration") or 0) > 60),
        calls[0] if calls else None,
    )
    if not target:
        print("  no call to probe")
        return

    cid = target.get("id")
    print(f"  probing call {cid} (no `fields` param - shows the default schema)\n")
    body = client.get(f"/a/{client.account}/calls/{cid}.json")

    for k in sorted(body.keys()):
        v = body[k]
        if isinstance(v, str) and len(v) > 90:
            v = v[:90] + f"... [{len(body[k])} chars]"
        print(f"    {k:<32} {v}")

    print("\n  requesting the diarized transcript explicitly:")
    body2 = client.get(
        f"/a/{client.account}/calls/{cid}.json",
        {"fields": "conversational_transcript,transcription,call_summary,recording"},
    )
    ct = body2.get("conversational_transcript")
    if ct:
        print(f"    conversational_transcript: PRESENT ({type(ct).__name__})")
        print(f"    preview: {json.dumps(ct)[:400]}")
    else:
        print("    conversational_transcript: null")
        print("    -> diarization not available; speaker split must come from")
        print("       Deepgram on the MP3s, or from parsing `transcription`")


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=25)
    args = ap.parse_args()

    load_env()
    client = Client(require("CALLRAIL_KEY"), require("CALLRAIL_ACCOUNT"))
    company = require("CALLRAIL_COMPANY")

    rule(f"PULLING FULL INDEX - LAST {args.months} MONTHS")
    calls = pull_index(client, company, args.months)

    abby, app_calls = report_landing_pages(calls)
    report_corpus(abby, app_calls)
    report_labels(calls, abby)
    probe_detail(client, calls)

    rule("DONE")
    print("  index cached at data/raw/index.json - no need to re-pull")
    print("  paste this output back into the chat")


if __name__ == "__main__":
    main()
