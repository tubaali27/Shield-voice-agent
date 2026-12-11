#!/usr/bin/env python3
"""
Find the real transcript cutoff - Shield Funding voice agent project.

The earlier estimate of 2026-06-05 came from the sparse 128-call Abby
corpus and the verify test sampled only calls one day before it, so the
boundary was never actually located.

This scans the whole 25-month index month by month, then narrows day by
day inside whichever month the transition happens. Costs ~40-70 requests.

Why it matters: if transcripts reach back months, the corpus is thousands
of calls with no transcription cost at all.

Usage:
    python find_cutoff.py
    python find_cutoff.py --per-month 3     # more samples, more confidence
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

BASE = "https://api.callrail.com/v3"
INDEX = Path("data/raw/index_tracking.json")
CACHE = Path("data/raw/cutoff_probe.json")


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
        and (c.get("duration") or 0) > 90
    )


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
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    for k, v in resp.headers.items():
                        kl = k.lower()
                        if kl == "x-rate-limit-hourly-used":
                            self.used = int(v)
                        elif kl == "x-rate-limit-hourly-allowed":
                            self.allowed = int(v)
                    body = json.loads(resp.read().decode("utf-8"))
                    time.sleep(1.2)
                    return body
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    w = int(e.headers.get("Retry-After", 60))
                    print(f"    429 - sleeping {w}s")
                    time.sleep(w)
                    continue
                raise SystemExit(f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:200]}")
            except urllib.error.URLError as e:
                print(f"    network error ({e.reason}) retry {attempt+1}/4")
                time.sleep(4 * (attempt + 1))
        raise SystemExit("gave up")


def probe(client, call, cache):
    """Return True/False/None for whether this call has a diarized transcript."""
    cid = call["id"]
    if cid in cache:
        return cache[cid]
    body = client.get(f"/a/{client.account}/calls/{cid}.json",
                      {"fields": "conversational_transcript,transcription,duration"})
    result = {
        "diarized": bool(body.get("conversational_transcript")),
        "plain": bool(body.get("transcription")),
        "date": (call.get("start_time") or "")[:10],
    }
    cache[cid] = result
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-month", type=int, default=2)
    args = ap.parse_args()

    load_env()
    key = os.environ.get("CALLRAIL_KEY")
    account = os.environ.get("CALLRAIL_ACCOUNT")
    if not key or not account:
        sys.exit("ERROR: CALLRAIL_KEY / CALLRAIL_ACCOUNT missing from .env")
    if not INDEX.exists():
        sys.exit(f"{INDEX} not found - run build_corpus.py first")

    client = Client(key, account)
    calls = json.loads(INDEX.read_text(encoding="utf-8"))
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}

    # bucket usable calls by month
    by_month = defaultdict(list)
    for c in calls:
        st = c.get("start_time") or ""
        if len(st) >= 7 and usable(c):
            by_month[st[:7]].append(c)

    months = sorted(by_month)
    rule(f"MONTH SCAN - {len(months)} months, {args.per_month} calls each")
    print(f"  {'month':<9} {'sampled':>8} {'diarized':>9} {'plain':>7}")

    results = {}
    for m in months:
        pool = sorted(by_month[m], key=lambda c: c.get("start_time") or "")
        # spread the samples across the month
        step = max(1, len(pool) // (args.per_month + 1))
        picks = [pool[min(i * step, len(pool) - 1)] for i in range(1, args.per_month + 1)]
        picks = list({c["id"]: c for c in picks}.values())

        d = p = 0
        for c in picks:
            r = probe(client, c, cache)
            d += r["diarized"]
            p += r["plain"]
        results[m] = (len(picks), d, p)
        flag = "  <-- transition?" if 0 < d < len(picks) else ""
        print(f"  {m:<9} {len(picks):>8} {d:>9} {p:>7}{flag}")

    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    # find the boundary: last month with zero, first month with all
    zero = [m for m in months if results[m][1] == 0]
    full = [m for m in months if results[m][1] == results[m][0] and results[m][0] > 0]

    rule("BOUNDARY")
    if not full:
        print("  No month had transcripts. Something is wrong - check the key.")
        return
    if not zero:
        print("  EVERY month sampled has transcripts.")
        print("  -> no cutoff at all. The full 25-month corpus is transcribed.")
        print("  -> Deepgram is unnecessary. Re-run window_corpus.py with")
        print("     --cutoff 2024-01-01 to take the whole thing.")
        return

    last_zero = zero[-1]
    first_full = full[0]
    print(f"  last month with NO transcripts:  {last_zero}")
    print(f"  first month FULLY transcribed:   {first_full}")

    # narrow inside the transition month
    target = first_full
    if last_zero < first_full:
        candidates = [m for m in months if last_zero <= m <= first_full]
        target = candidates[len(candidates) // 2] if len(candidates) > 2 else first_full

    rule(f"DAY SCAN INSIDE {target}")
    pool = sorted(by_month[target], key=lambda c: c.get("start_time") or "")
    picks = [pool[i] for i in range(0, len(pool), max(1, len(pool) // 10))][:12]
    for c in picks:
        r = probe(client, c, cache)
        print(f"  {r['date']}  diarized={'YES' if r['diarized'] else 'no ':<4} "
              f"plain={'YES' if r['plain'] else 'no'}")

    CACHE.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    # count the corpus available from the earliest transcribed date we saw
    dated = sorted((v["date"], v["diarized"]) for v in cache.values() if v["date"])
    earliest_yes = next((d for d, ok in dated if ok), None)

    rule("WHAT THIS MEANS FOR THE CORPUS")
    if earliest_yes:
        pool_size = sum(1 for c in calls
                        if usable(c) and (c.get("start_time") or "")[:10] >= earliest_yes)
        print(f"  earliest call confirmed transcribed: {earliest_yes}")
        print(f"  usable calls from that date onward:  {pool_size}")
        print(f"\n  next: python window_corpus.py --cutoff {earliest_yes} --fetch")
        print(f"  fetch cost: ~{pool_size} requests, ~{pool_size*1.2/60:.0f} min")
    print(f"\n  hourly_used so far: {client.used}")
    print(f"  probe cache: {CACHE} (re-runs are free)")


if __name__ == "__main__":
    main()
