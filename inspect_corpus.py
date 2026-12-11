#!/usr/bin/env python3
"""
Corpus inspection - Shield Funding voice agent project.

Reads what is already on disk in data/raw/calls/. Makes ZERO API calls.

Answers:
  1. Is there a transcript cutoff date, and where is it?
  2. Does plain `transcription` reach further back than `conversational_transcript`?
  3. Do recordings exist for the calls that lack transcripts? (Deepgram fallback)
  4. What do the human agents actually say? (first mining output)

Usage:
    python inspect_corpus.py
    python inspect_corpus.py --greetings 15
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

CALLS = Path("data/raw/calls")

# Lines the phone system speaks before the human does.
IVR_PATTERNS = [
    r"your call is being (transferred|connected)",
    r"this call (may|is) be(ing)? (recorded|monitored)",
    r"please hold",
    r"^thank you for calling\.?$",
]


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def load():
    if not CALLS.exists():
        raise SystemExit(f"{CALLS} not found - run build_corpus.py --fetch first")
    out = []
    for f in sorted(CALLS.glob("*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            print(f"  skipping unreadable {f.name}")
    return out


def month(c):
    st = c.get("start_time") or (c.get("_index_row") or {}).get("start_time") or ""
    return st[:7] if len(st) >= 7 else "unknown"


def day(c):
    st = c.get("start_time") or (c.get("_index_row") or {}).get("start_time") or ""
    return st[:10] if len(st) >= 10 else "unknown"


# ------------------------------------------------------------------ coverage

def coverage(calls):
    rule("TRANSCRIPT COVERAGE BY MONTH")
    print(f"  {'month':<10} {'calls':>6} {'diarized':>9} {'plain':>7} {'recording':>10}")

    by_month = defaultdict(lambda: Counter())
    for c in calls:
        m = month(c)
        b = by_month[m]
        b["n"] += 1
        if c.get("conversational_transcript"):
            b["diar"] += 1
        if c.get("transcription"):
            b["plain"] += 1
        if c.get("recording"):
            b["rec"] += 1

    for m in sorted(by_month):
        b = by_month[m]
        print(f"  {m:<10} {b['n']:>6} {b['diar']:>9} {b['plain']:>7} {b['rec']:>10}")

    tot = Counter()
    for b in by_month.values():
        tot.update(b)
    print(f"  {'TOTAL':<10} {tot['n']:>6} {tot['diar']:>9} {tot['plain']:>7} {tot['rec']:>10}")
    return by_month


def find_cutoff(calls):
    rule("CUTOFF DETECTION")

    with_t = sorted(day(c) for c in calls if c.get("conversational_transcript"))
    without = sorted(day(c) for c in calls if not c.get("conversational_transcript"))

    if not with_t:
        print("  no diarized transcripts at all in this corpus")
    else:
        print(f"  diarized transcripts span:   {with_t[0]}  ->  {with_t[-1]}")
        print(f"  calls WITHOUT one span:      {without[0] if without else '-'}"
              f"  ->  {without[-1] if without else '-'}")

        if without and without[-1] < with_t[0]:
            print(f"\n  CLEAN CUTOFF at {with_t[0]}")
            print("  Every call before that date lacks a diarized transcript;")
            print("  every call after it has one. This is a retention or")
            print("  feature-activation boundary, not random gaps.")
        else:
            print("\n  No clean boundary - transcripts are interleaved with gaps.")
            print("  Cause is per-call (voicemail, too short) rather than a date rule.")

    plain_t = sorted(day(c) for c in calls if c.get("transcription"))
    if plain_t:
        print(f"\n  plain `transcription` spans: {plain_t[0]}  ->  {plain_t[-1]}")
        if with_t and plain_t[0] < with_t[0]:
            print("  -> plain transcripts reach FURTHER BACK than diarized ones.")
            print("     Usable for content mining; speaker split needs other means.")
        else:
            print("  -> same window as diarized. No extra reach.")


def deepgram_case(calls):
    rule("DEEPGRAM FALLBACK - IS IT VIABLE?")

    need = [c for c in calls if not c.get("conversational_transcript")]
    have_audio = [c for c in need if c.get("recording")]

    print(f"  calls lacking a diarized transcript: {len(need)}")
    print(f"  of those, with a recording:          {len(have_audio)}")

    if not need:
        print("  -> nothing to recover")
        return

    secs = sum((c.get("recording_duration") or c.get("duration") or 0) for c in have_audio)
    hours = secs / 3600
    print(f"  audio to transcribe:                 {hours:.1f} hours")
    print(f"  Deepgram Nova estimate:              ${hours * 0.43:.2f}")

    pct = len(have_audio) / len(need) * 100 if need else 0
    print(f"\n  recovery rate: {pct:.0f}% of the missing calls have audio")
    if pct > 80:
        print("  -> viable. Recover the full corpus for a few dollars.")
    elif pct > 40:
        print("  -> partial recovery. Worth doing, but corpus stays short.")
    else:
        print("  -> most missing calls have no audio either. Not recoverable.")


# ------------------------------------------------------------------- mining

def is_ivr(phrase):
    p = phrase.lower().strip()
    return any(re.search(pat, p) for pat in IVR_PATTERNS)


def first_agent_lines(transcript, n=2):
    """Agent phrases after skipping the IVR whisper."""
    out = []
    for turn in transcript:
        if turn.get("speaker") != "agent":
            continue
        phrase = (turn.get("phrase") or "").strip()
        if not phrase or is_ivr(phrase):
            continue
        out.append(phrase)
        if len(out) >= n:
            break
    return out


def greetings(calls, limit):
    rule("GREETINGS - FIRST MINING OUTPUT")

    have = [c for c in calls if c.get("conversational_transcript")]
    if not have:
        print("  no diarized transcripts to mine")
        return

    have.sort(key=day)
    names = Counter()

    for c in have[:limit]:
        lines = first_agent_lines(c["conversational_transcript"], n=2)
        print(f"\n  [{day(c)}] {c.get('id', '')[:20]}  {c.get('duration')}s")
        for ln in lines:
            print(f"      {ln[:150]}")
        for ln in lines:
            for m in re.finditer(r"\bthis is (\w+)", ln, re.I):
                names[m.group(1).title()] += 1

    if names:
        print("\n  agent names heard in greetings:")
        for nm, n in names.most_common():
            print(f"    {n:>3}  {nm}")
        print("\n  If these are Abby Connect receptionists, the name is a reliable")
        print("  label for expanding the corpus beyond the landing-page filter.")
        print("  If they are Shield's own reps, this corpus is already mixed.")


def shape(calls):
    rule("CORPUS SHAPE")
    have = [c for c in calls if c.get("conversational_transcript")]
    if not have:
        return
    durs = sorted((c.get("duration") or 0) for c in have)
    turns = [len(c["conversational_transcript"]) for c in have]
    print(f"  calls with transcript: {len(have)}")
    print(f"  duration  median {durs[len(durs)//2]}s   min {durs[0]}s   max {durs[-1]}s")
    print(f"  turns     median {sorted(turns)[len(turns)//2]}   "
          f"min {min(turns)}   max {max(turns)}")

    lp = Counter((c.get("_index_row") or {}).get("landing_page_url", "?") for c in have)
    print("\n  landing pages represented:")
    for url, n in lp.most_common(5):
        print(f"    {n:>4}  {str(url)[:70]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--greetings", type=int, default=15)
    args = ap.parse_args()

    calls = load()
    print(f"loaded {len(calls)} call records from {CALLS}")

    coverage(calls)
    find_cutoff(calls)
    deepgram_case(calls)
    shape(calls)
    greetings(calls, args.greetings)

    rule("DONE")
    print("  paste this output back into the chat")


if __name__ == "__main__":
    main()
