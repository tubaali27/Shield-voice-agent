#!/usr/bin/env python3
"""
Window corpus builder - Shield Funding voice agent project.

The landing-page filter measures where the CALLER came from, not who
ANSWERED. Abby Connect answers calls from every landing page, so filtering
on new-abby-connect found only 143 of what are probably far more.

The reliable signal is the greeting - an answering-service pool shows many
different receptionist names, a Shield rep shows the same name repeatedly.
But greetings need transcripts, and transcripts only exist after 2026-06-05.

So: take EVERY call in the transcript window, fetch it, classify by greeting.

Stages:
    python window_corpus.py                 # offline count - is the pool big enough?
    python window_corpus.py --verify        # ~8 API calls: is the cutoff account-wide?
    python window_corpus.py --fetch         # pull the whole window (resumable)
    python window_corpus.py --classify      # offline: who answered each call?

Usage note: --fetch is the expensive stage. Run --analyze and --verify first.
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
from pathlib import Path

BASE = "https://api.callrail.com/v3"
CUTOFF = "2026-06-05"

DETAIL_FIELDS = (
    "conversational_transcript,transcription,call_summary,landing_page_url,"
    "source,duration,start_time,customer_name,customer_phone_number,"
    "tracking_phone_number,answered,direction,recording,tags,call_type"
)

RAW = Path("data/raw")
CALLS = RAW / "calls"
INDEX = RAW / "index_tracking.json"

IVR = [
    r"your call is being (transferred|connected)",
    r"this call (may|is) be(ing)? (recorded|monitored)",
    r"please hold",
    r"^thank you for calling\.?$",
]

RECEPTIONIST_PHRASES = [
    r"may i ask who'?s calling",
    r"who'?s calling,? please",
    r"may i (please )?have your (last )?name",
    r"whom may i say is calling",
]


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def load_env(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def usable(c):
    return (
        c.get("direction") == "inbound"
        and c.get("answered")
        and (c.get("duration") or 0) > 60
    )


def day(c):
    st = c.get("start_time") or ""
    return st[:10] if len(st) >= 10 else ""


# ----------------------------------------------------------------------- http

class Client:
    def __init__(self, key, account):
        self.key, self.account = key, account
        self.used, self.allowed = 0, 1000

    def get(self, path, params=None):
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url,
            headers={"Authorization": f'Token token="{self.key}"',
                     "Accept": "application/json"},
        )
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    for k, v in resp.headers.items():
                        kl = k.lower()
                        if kl == "x-rate-limit-hourly-used":
                            self.used = int(v)
                        elif kl == "x-rate-limit-hourly-allowed":
                            self.allowed = int(v)
                    body = json.loads(resp.read().decode("utf-8"))
                    frac = self.used / max(self.allowed, 1)
                    time.sleep(10 if frac > 0.9 else 4 if frac > 0.7 else 1.2)
                    return body
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", 60))
                    print(f"    429 - sleeping {wait}s")
                    time.sleep(wait)
                    continue
                raise SystemExit(f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:300]}")
            except urllib.error.URLError as e:
                print(f"    network error ({e.reason}) retry {attempt+1}/5")
                time.sleep(5 * (attempt + 1))
        raise SystemExit("gave up after 5 retries")


# ------------------------------------------------------------------- stage 1

def load_index():
    if not INDEX.exists():
        sys.exit(f"{INDEX} not found - run build_corpus.py first")
    return json.loads(INDEX.read_text(encoding="utf-8"))


def analyze(calls):
    rule(f"TRANSCRIPT WINDOW ({CUTOFF} onwards) - OFFLINE COUNT")

    window = [c for c in calls if day(c) >= CUTOFF]
    good = [c for c in window if usable(c)]

    print(f"  all calls in account (25 months):   {len(calls)}")
    print(f"  calls on/after {CUTOFF}:          {len(window)}")
    print(f"  of those, inbound/answered/>60s:    {len(good)}")

    print("\n  by month:")
    per = Counter(c["start_time"][:7] for c in window if c.get("start_time"))
    perg = Counter(c["start_time"][:7] for c in good if c.get("start_time"))
    for m in sorted(per):
        print(f"    {m}   all={per[m]:>4}   usable={perg[m]:>4}")

    print("\n  landing pages inside the window (usable calls only):")
    lp = Counter((c.get("landing_page_url") or "(none)") for c in good)
    for url, n in lp.most_common(12):
        print(f"    {n:>5}  {str(url)[:78]}")

    abby_lp = sum(1 for c in good if "new-abby-connect" in (c.get("landing_page_url") or ""))
    print(f"\n  the old filter would have kept: {abby_lp} of these {len(good)}")

    mins = len(good) * 1.2 / 60
    print(f"\n  FETCH COST: {len(good)} requests, ~{mins:.0f} min, "
          f"{len(good)/10000*100:.1f}% of the daily budget")

    if len(good) >= 400:
        print("  -> large pool. After classification you should land well above target.")
    elif len(good) >= 150:
        print("  -> workable pool. Classification will cut it down, so expect less.")
    else:
        print("  -> small pool. The window may be too short; consider Deepgram on")
        print("     older recordings after all.")

    return good


# ------------------------------------------------------------------- stage 2

def verify(client, calls):
    rule("IS THE CUTOFF ACCOUNT-WIDE, OR SPECIFIC TO THE ABBY CALLS?")

    before = [c for c in calls if c.get("start_time") and day(c) < CUTOFF and usable(c)
              and "new-abby-connect" not in (c.get("landing_page_url") or "")]
    after = [c for c in calls if day(c) >= CUTOFF and usable(c)
             and "new-abby-connect" not in (c.get("landing_page_url") or "")]

    before.sort(key=day, reverse=True)
    after.sort(key=day)

    print(f"  sampling 4 non-Abby calls before {CUTOFF} and 4 after\n")
    for label, sample in (("BEFORE", before[:4]), ("AFTER", after[:4])):
        for c in sample:
            body = client.get(f"/a/{client.account}/calls/{c['id']}.json",
                              {"fields": "conversational_transcript,transcription,duration"})
            d = "YES" if body.get("conversational_transcript") else "no"
            p = "YES" if body.get("transcription") else "no"
            print(f"    {label:<7} {day(c)}  diarized={d:<4} plain={p:<4} "
                  f"{str(c.get('landing_page_url'))[:44]}")

    print("\n  If BEFORE rows are all 'no' and AFTER rows are all 'YES', the cutoff")
    print("  is account-wide and the window plan holds. Mixed results mean the")
    print("  gate is per-tracking-number and needs a different approach.")


# ------------------------------------------------------------------- stage 3

def fetch(client, selected):
    CALLS.mkdir(parents=True, exist_ok=True)
    todo = [c for c in selected if not (CALLS / f"{c['id']}.json").exists()]
    print(f"  {len(selected)} in window, {len(selected)-len(todo)} already on disk, "
          f"{len(todo)} to fetch")
    if not todo:
        return
    print(f"  estimated ~{len(todo)*1.2/60:.0f} min. Safe to interrupt and resume.\n")

    diar = 0
    for i, c in enumerate(todo, 1):
        body = client.get(f"/a/{client.account}/calls/{c['id']}.json",
                          {"fields": DETAIL_FIELDS})
        body["_index_row"] = c
        (CALLS / f"{c['id']}.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
        if body.get("conversational_transcript"):
            diar += 1
        if i % 25 == 0 or i == len(todo):
            print(f"    {i}/{len(todo)}  diarized={diar}  hourly_used={client.used}")
    print(f"\n  done. {diar}/{len(todo)} diarized.")


# ------------------------------------------------------------------- stage 4

def is_ivr(p):
    pl = p.lower().strip()
    return any(re.search(x, pl) for x in IVR)


def greeting_of(transcript):
    for turn in transcript:
        if turn.get("speaker") != "agent":
            continue
        ph = (turn.get("phrase") or "").strip()
        if ph and not is_ivr(ph):
            return ph
    return ""


def agent_name(greeting):
    for pat in (r"this is ([A-Za-z]+)", r"my name is ([A-Za-z]+)",
                r"\b([A-Z][a-z]+) speaking", r"mrs?\.? ([A-Za-z]+) speaking"):
        m = re.search(pat, greeting, re.I)
        if m:
            return m.group(1).title()
    return None


def classify():
    rule("CLASSIFICATION BY GREETING - WHO ANSWERED?")

    records = []
    for f in sorted(CALLS.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        t = d.get("conversational_transcript")
        if not t:
            continue
        g = greeting_of(t)
        records.append({
            "id": d["id"],
            "date": (d.get("start_time") or "")[:10],
            "duration": d.get("duration"),
            "greeting": g,
            "name": agent_name(g),
            "receptionist": any(
                re.search(p, " ".join(
                    (x.get("phrase") or "") for x in t[:12] if x.get("speaker") == "agent"
                ), re.I) for p in RECEPTIONIST_PHRASES
            ),
            "landing": (d.get("_index_row") or {}).get("landing_page_url"),
        })

    if not records:
        print("  no transcripts on disk - run --fetch first")
        return

    print(f"  transcribed calls on disk: {len(records)}")

    names = Counter(r["name"] for r in records if r["name"])
    unnamed = sum(1 for r in records if not r["name"])
    print(f"  greeting yielded a name:   {len(records)-unnamed}")
    print(f"  no name extracted:         {unnamed}")

    print(f"\n  {'name':<14} {'calls':>6}  {'w/ receptionist script':>22}")
    for nm, n in names.most_common(30):
        rec = sum(1 for r in records if r["name"] == nm and r["receptionist"])
        print(f"  {nm:<14} {n:>6}  {rec:>22}")

    singles = sum(n for nm, n in names.items() if n <= 2)
    heavy = sum(n for nm, n in names.items() if n >= 8)
    print(f"\n  calls whose agent name appears <=2 times: {singles}  (pool behaviour)")
    print(f"  calls whose agent name appears >=8 times: {heavy}  (dedicated rep)")

    rec_total = sum(1 for r in records if r["receptionist"])
    print(f"  calls using the receptionist script:      {rec_total}")

    out = RAW / "classified.json"
    out.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"\n  saved -> {out}")

    print("\n  sample greetings from the most common names:")
    for nm, _ in names.most_common(6):
        ex = next(r for r in records if r["name"] == nm)
        print(f"    [{nm}] {ex['greeting'][:110]}")


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--classify", action="store_true")
    ap.add_argument("--cutoff", default=CUTOFF)
    args = ap.parse_args()

    globals()["CUTOFF"] = args.cutoff

    if args.classify:
        classify()
        return

    load_env()
    calls = load_index()
    good = analyze(calls)

    if args.verify or args.fetch:
        key = os.environ.get("CALLRAIL_KEY")
        account = os.environ.get("CALLRAIL_ACCOUNT")
        if not key or not account:
            sys.exit("ERROR: CALLRAIL_KEY / CALLRAIL_ACCOUNT missing from .env")
        client = Client(key, account)

        if args.verify:
            verify(client, calls)
        if args.fetch:
            rule("FETCHING WINDOW CORPUS")
            fetch(client, good)
            print("\n  next: python window_corpus.py --classify")

    rule("DONE")


if __name__ == "__main__":
    main()
