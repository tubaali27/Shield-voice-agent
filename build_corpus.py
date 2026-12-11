#!/usr/bin/env python3
"""
Corpus builder - Shield Funding voice agent project.

Stage 1 (--analyze, default):
    Re-pulls the index WITH tracking_phone_number, then cross-tabs
    tracking number against landing page. Tests the hypothesis that the
    landing-page filter undercounts Abby Connect calls, because callers
    with no web session have landing_page_url = null.

Stage 2 (--fetch):
    Pulls full detail (including the diarized conversational_transcript)
    for the selected corpus. Resumable - skips calls already on disk.

Stage 3 (--recordings):
    Downloads MP3s for the selected corpus. Needed for voice/pacing work
    in Part C, not for mining.

Usage:
    python build_corpus.py                      # analyse, decide the filter
    python build_corpus.py --fetch              # pull details for Abby corpus
    python build_corpus.py --fetch --tracking +18889251051
    python build_corpus.py --fetch --reps 150   # sample rep calls for the KB
    python build_corpus.py --recordings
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
    "landing_page_url,duration,direction,answered,start_time,"
    "tracking_phone_number,customer_phone_number,source,call_type"
)

# If the API 400s on this, trim the tail - some fields vary by plan.
DETAIL_FIELDS = (
    "conversational_transcript,transcription,call_summary,landing_page_url,"
    "source,duration,start_time,customer_name,customer_phone_number,"
    "tracking_phone_number,answered,direction,recording,tags,call_type"
)

DATA = Path("data")
RAW = DATA / "raw"
CALLS = RAW / "calls"
AUDIO = RAW / "recordings"


# ---------------------------------------------------------------------- setup

def load_env(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def require(name):
    v = os.environ.get(name)
    if not v:
        sys.exit(f"ERROR: {name} not set in .env")
    return v


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


# ----------------------------------------------------------------------- http

class Client:
    def __init__(self, key, account):
        self.key = key
        self.account = account
        self.used = 0
        self.allowed = 1000

    def _request(self, url, binary=False):
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f'Token token="{self.key}"',
                "Accept": "*/*" if binary else "application/json",
            },
        )
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    for k, v in resp.headers.items():
                        kl = k.lower()
                        if kl == "x-rate-limit-hourly-used":
                            self.used = int(v)
                        elif kl == "x-rate-limit-hourly-allowed":
                            self.allowed = int(v)
                    payload = resp.read()
                    ctype = resp.headers.get("Content-Type", "")
                    self._pace()
                    if binary and "json" not in ctype:
                        return payload
                    try:
                        return json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        return payload
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", 60))
                    print(f"    429 - sleeping {wait}s")
                    time.sleep(wait)
                    continue
                body = e.read().decode("utf-8", "replace")[:300]
                if e.code == 400:
                    print(f"    400 Bad Request: {body}")
                    print("    -> a requested field may not exist on this plan;")
                    print("       trim DETAIL_FIELDS at the top of this file")
                raise SystemExit(f"HTTP {e.code}: {body}")
            except urllib.error.URLError as e:
                print(f"    network error ({e.reason}) retry {attempt + 1}/5")
                time.sleep(5 * (attempt + 1))
        raise SystemExit("gave up after 5 retries")

    def get(self, path, params=None, binary=False):
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self._request(url, binary=binary)

    def get_url(self, url, binary=True):
        return self._request(url, binary=binary)

    def _pace(self):
        frac = self.used / max(self.allowed, 1)
        time.sleep(10 if frac > 0.9 else 4 if frac > 0.7 else 1.2)


# ------------------------------------------------------------------- stage 1

def pull_index(client, company, months=25):
    dest = RAW / "index_tracking.json"
    if dest.exists():
        print(f"  using cached {dest}")
        return json.loads(dest.read_text(encoding="utf-8"))

    RAW.mkdir(parents=True, exist_ok=True)
    end = date.today()
    start = end - timedelta(days=int(months * 30.44))
    calls, page = [], 1

    while True:
        body = client.get(
            f"/a/{client.account}/calls.json",
            {
                "company_id": company, "per_page": 250, "page": page,
                "fields": INDEX_FIELDS,
                "start_date": start.isoformat(), "end_date": end.isoformat(),
            },
        )
        batch = body.get("calls", [])
        calls.extend(batch)
        print(f"  page {page:>3}: {len(calls)}/{body.get('total_records')}")
        if len(batch) < 250:
            break
        page += 1

    dest.write_text(json.dumps(calls, indent=2), encoding="utf-8")
    print(f"  saved -> {dest}")
    return calls


def usable(c):
    return (
        c.get("direction") == "inbound"
        and c.get("answered")
        and (c.get("duration") or 0) > 60
    )


def analyze(calls):
    rule("TRACKING NUMBER vs LANDING PAGE")

    abby_lp = [c for c in calls if "new-abby-connect" in (c.get("landing_page_url") or "")]
    print(f"  calls with the abby landing page: {len(abby_lp)}")

    # which tracking numbers do those calls arrive on?
    tn_of_abby = Counter(c.get("tracking_phone_number") for c in abby_lp)
    print("\n  tracking numbers used by abby-landing-page calls:")
    for tn, n in tn_of_abby.most_common(10):
        print(f"    {n:>5}  {tn}")

    print("\n  for each of those tracking numbers, ALL calls it received:")
    print(f"    {'tracking number':<20} {'total':>7} {'usable':>7} {'no LP':>7}")
    candidates = []
    for tn, _ in tn_of_abby.most_common(5):
        same_tn = [c for c in calls if c.get("tracking_phone_number") == tn]
        u = [c for c in same_tn if usable(c)]
        no_lp = [c for c in same_tn if not c.get("landing_page_url")]
        print(f"    {str(tn):<20} {len(same_tn):>7} {len(u):>7} {len(no_lp):>7}")
        candidates.append((tn, len(u)))

    print("\n  READ THIS:")
    best = max(candidates, key=lambda x: x[1]) if candidates else (None, 0)
    if best[1] > len(abby_lp) * 1.3:
        print(f"    Tracking number {best[0]} received {best[1]} usable calls,")
        print(f"    well above the {len(abby_lp)} found by landing page alone.")
        print("    -> the landing-page filter IS undercounting.")
        print(f"    -> run:  python build_corpus.py --fetch --tracking {best[0]}")
        print("    Caveat: confirm this number is Abby-only. If Shield's own reps")
        print("    also answer it, the corpus will be mixed. Check 3 transcripts.")
    else:
        print("    No meaningful gain from the tracking-number filter.")
        print("    -> the landing page is the right filter. run: --fetch")

    # top tracking numbers overall, for orientation
    rule("BUSIEST TRACKING NUMBERS OVERALL")
    tn_all = Counter(c.get("tracking_phone_number") for c in calls if usable(c))
    for tn, n in tn_all.most_common(12):
        print(f"    {n:>6}  {tn}")


# ------------------------------------------------------------------- stage 2

def select(calls, tracking, reps):
    if tracking:
        sel = [c for c in calls if c.get("tracking_phone_number") == tracking and usable(c)]
        label = f"tracking={tracking}"
    else:
        sel = [c for c in calls
               if "new-abby-connect" in (c.get("landing_page_url") or "") and usable(c)]
        label = "landing_page=new-abby-connect"

    print(f"  primary corpus ({label}): {len(sel)} calls")

    if reps:
        app = re.compile(r"secure-application", re.I)
        pool = [c for c in calls
                if app.search(c.get("landing_page_url") or "") and usable(c)]
        pool.sort(key=lambda c: c.get("start_time") or "", reverse=True)
        chosen = pool[:reps]
        print(f"  rep-call sample (for the knowledge base): {len(chosen)} of {len(pool)}")
        sel = sel + chosen

    return sel


def fetch_details(client, selected):
    CALLS.mkdir(parents=True, exist_ok=True)
    todo = [c for c in selected if not (CALLS / f"{c['id']}.json").exists()]
    print(f"  {len(selected)} selected, {len(selected) - len(todo)} already on disk, "
          f"{len(todo)} to fetch")
    if not todo:
        return

    est = len(todo) * 1.2 / 60
    print(f"  estimated time: ~{est:.0f} min\n")

    diarized = 0
    for i, c in enumerate(todo, 1):
        cid = c["id"]
        body = client.get(f"/a/{client.account}/calls/{cid}.json",
                          {"fields": DETAIL_FIELDS})
        # keep the index row alongside the detail - landing page lives there
        body["_index_row"] = c
        (CALLS / f"{cid}.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
        if body.get("conversational_transcript"):
            diarized += 1
        if i % 10 == 0 or i == len(todo):
            print(f"    {i}/{len(todo)}  diarized={diarized}  hourly_used={client.used}")

    print(f"\n  done. {diarized}/{len(todo)} had a diarized transcript.")
    if diarized < len(todo):
        print("  -> calls without one are usually voicemails or very short calls.")


# ------------------------------------------------------------------- stage 3

def fetch_recordings(client, selected):
    AUDIO.mkdir(parents=True, exist_ok=True)
    todo = []
    for c in selected:
        f = CALLS / f"{c['id']}.json"
        if not f.exists():
            continue
        if (AUDIO / f"{c['id']}.mp3").exists():
            continue
        detail = json.loads(f.read_text(encoding="utf-8"))
        if detail.get("recording"):
            todo.append((c["id"], detail["recording"]))

    print(f"  {len(todo)} recordings to download")
    ok = 0
    for i, (cid, url) in enumerate(todo, 1):
        try:
            payload = client.get_url(url, binary=True)
            if isinstance(payload, dict):          # endpoint returned a temp URL
                real = payload.get("url") or payload.get("recording")
                if not real:
                    continue
                payload = client.get_url(real, binary=True)
            if isinstance(payload, (bytes, bytearray)) and len(payload) > 1000:
                (AUDIO / f"{cid}.mp3").write_bytes(payload)
                ok += 1
        except SystemExit:
            print(f"    failed: {cid}")
        if i % 10 == 0 or i == len(todo):
            print(f"    {i}/{len(todo)}  saved={ok}")
    print(f"\n  {ok} MP3s in {AUDIO}")


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true", help="pull call details")
    ap.add_argument("--recordings", action="store_true", help="download MP3s")
    ap.add_argument("--tracking", help="filter by tracking number instead of landing page")
    ap.add_argument("--reps", type=int, default=0,
                    help="also sample N secure-application calls for the KB")
    ap.add_argument("--months", type=int, default=25)
    args = ap.parse_args()

    load_env()
    client = Client(require("CALLRAIL_KEY"), require("CALLRAIL_ACCOUNT"))
    company = require("CALLRAIL_COMPANY")

    rule("INDEX")
    calls = pull_index(client, company, args.months)
    print(f"  {len(calls)} calls in window")

    if not args.fetch and not args.recordings:
        analyze(calls)
        rule("NEXT")
        print("  pick a filter above, then run --fetch")
        return

    rule("CORPUS SELECTION")
    selected = select(calls, args.tracking, args.reps)

    if args.fetch:
        rule("FETCHING DETAILS")
        fetch_details(client, selected)

    if args.recordings:
        rule("DOWNLOADING RECORDINGS")
        fetch_recordings(client, selected)

    rule("DONE")
    print(f"  details:    {CALLS}")
    print(f"  recordings: {AUDIO}")


if __name__ == "__main__":
    main()
