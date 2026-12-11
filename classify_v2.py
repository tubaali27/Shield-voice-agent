#!/usr/bin/env python3
"""
Corpus classifier v2 - Shield Funding voice agent project.

v1 used agent-name frequency to separate an answering-service pool from
dedicated reps. That failed: 862 calls spread across 30+ names with no
heavy hitters (top name = 27 calls). The whole pool IS the answering
service, so name frequency carries no signal.

The real signal is the receptionist script, which every one of them reads:

    "Good afternoon, Shield Funding. This is {name}. May I ask who's calling?"

But CallRail's ASR mangles it badly:
    "May ask his calling please"      -> may I ask who's calling
    "May I answers? Call in, please"  -> may I ask who's calling
    "May I ask this pollen, please"   -> may I ask who's calling

So v1's exact-match detector undercounted. This uses fuzzy multi-signal
scoring instead, and dumps the non-matching calls so we can see what
they actually are.

Fully offline. Reads data/raw/calls/. No API calls.

Usage:
    python classify_v2.py
    python classify_v2.py --show-other 25
    python classify_v2.py --dump-abby       # write the corpus manifest
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

CALLS = Path("data/raw/calls")
RAW = Path("data/raw")
CORPUS = Path("data/corpus")

IVR = [
    r"your call is being (transferred|connected)",
    r"this call (may|is) be(ing)? (recorded|monitored)",
    r"please hold",
    r"^thank you for calling\.?$",
    r"^(hello|hi)[.?!]*$",
]

# ---- signals -----------------------------------------------------------
# Each tolerates ASR garble. Tested against real mangled transcripts.

SIG_BRAND = re.compile(r"shield\s*fund", re.I)
SIG_TIMEOFDAY = re.compile(r"good\s+(morning|afternoon|evening)", re.I)
SIG_SELFINTRO = re.compile(r"(this is|my name is|\bspeaking\b|mrs?\.?\s+\w+\s+speaking)", re.I)

# "may I ask who's calling" and every garbled cousin of it
SIG_WHOCALLING = re.compile(
    r"\bmay\s+i?\s*\w{0,8}\b.{0,25}?\b(call|pollen|name)"
    r"|who'?s?\s+call"
    r"|whom\s+may\s+i",
    re.I,
)
SIG_LASTNAME = re.compile(r"(have|get|ask)\s+(your|the)\s+(last\s+)?name|and\s+your\s+last\s+name", re.I)
SIG_SPELLBACK = re.compile(
    r"can\s+you\s+spell|spell\s+(that|it|your)|"
    r"\b(?:[a-z][\s,.]+){3,}\b",   # letter-by-letter dictation
    re.I,
)

# rep-style openers, which look nothing like the receptionist script
SIG_REPSTYLE = re.compile(
    r"how\s+(can|may)\s+i\s+help|how\s+are\s+you\s+doing|"
    r"with\s+shield\s+fund|thanks\s+for\s+call",
    re.I,
)


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def is_ivr(p):
    pl = p.lower().strip()
    return any(re.search(x, pl) for x in IVR)


def agent_phrases(transcript, limit=None):
    out = []
    for turn in transcript:
        if turn.get("speaker") != "agent":
            continue
        ph = (turn.get("phrase") or "").strip()
        if ph and not is_ivr(ph):
            out.append(ph)
            if limit and len(out) >= limit:
                break
    return out


def agent_name(text):
    for pat in (r"this is ([A-Za-z]+)", r"my name is ([A-Za-z]+)",
                r"mrs?\.?\s+([A-Za-z]+)\s+speaking", r"\b([A-Z][a-z]+) speaking"):
        m = re.search(pat, text, re.I)
        if m:
            return m.group(1).title()
    return None


def score(call_turns):
    """Multi-signal score. Opening is what identifies the role."""
    opening = " ".join(agent_phrases(call_turns, limit=4))
    whole = " ".join(agent_phrases(call_turns, limit=25))

    s = {
        "brand": bool(SIG_BRAND.search(opening)),
        "timeofday": bool(SIG_TIMEOFDAY.search(opening)),
        "selfintro": bool(SIG_SELFINTRO.search(opening)),
        "whocalling": bool(SIG_WHOCALLING.search(opening)),
        "lastname": bool(SIG_LASTNAME.search(whole)),
        "spellback": bool(SIG_SPELLBACK.search(whole)),
        "repstyle": bool(SIG_REPSTYLE.search(opening)),
    }
    s["total"] = sum(
        s[k] for k in ("brand", "timeofday", "selfintro", "whocalling", "lastname", "spellback")
    )
    return s, opening


def classify_one(detail):
    t = detail.get("conversational_transcript")
    if not t:
        return None
    s, opening = score(t)

    # the receptionist script needs the branded self-intro plus one more signal
    if s["brand"] and s["selfintro"] and s["total"] >= 3:
        label = "abby"
    elif s["repstyle"] and not s["whocalling"]:
        label = "rep"
    elif s["total"] >= 4:
        label = "abby"          # garbled brand, but everything else lines up
    else:
        label = "other"

    return {
        "id": detail["id"],
        "date": (detail.get("start_time") or "")[:10],
        "duration": detail.get("duration"),
        "turns": len(t),
        "name": agent_name(opening),
        "label": label,
        "signals": s,
        "opening": opening[:220],
        "landing": (detail.get("_index_row") or {}).get("landing_page_url"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-other", type=int, default=18)
    ap.add_argument("--dump-abby", action="store_true")
    args = ap.parse_args()

    if not CALLS.exists():
        raise SystemExit(f"{CALLS} not found")

    records = []
    for f in sorted(CALLS.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        r = classify_one(d)
        if r:
            records.append(r)

    rule("CLASSIFICATION v2 - FUZZY MULTI-SIGNAL")
    print(f"  calls with transcripts: {len(records)}")

    labels = Counter(r["label"] for r in records)
    for lab in ("abby", "rep", "other"):
        n = labels.get(lab, 0)
        print(f"  {lab:<8} {n:>5}  ({n/len(records)*100:.0f}%)")

    rule("SIGNAL BREAKDOWN")
    print(f"  {'signal':<14} {'fires on':>9}")
    for k in ("brand", "timeofday", "selfintro", "whocalling", "lastname", "spellback", "repstyle"):
        n = sum(1 for r in records if r["signals"][k])
        print(f"  {k:<14} {n:>9}")

    print("\n  v1 exact-match receptionist count was 496.")
    ab = labels.get("abby", 0)
    print(f"  v2 fuzzy count is {ab}  (delta {ab - 496:+d})")

    rule("ABBY CORPUS SHAPE")
    abby = [r for r in records if r["label"] == "abby"]
    if abby:
        durs = sorted(r["duration"] or 0 for r in abby)
        turns = sorted(r["turns"] for r in abby)
        print(f"  calls:    {len(abby)}")
        print(f"  duration  median {durs[len(durs)//2]}s   p10 {durs[len(durs)//10]}s   "
              f"p90 {durs[-max(1,len(durs)//10)]}s")
        print(f"  turns     median {turns[len(turns)//2]}   min {turns[0]}   max {turns[-1]}")
        names = Counter(r["name"] for r in abby if r["name"])
        print(f"  distinct agent names: {len(names)}")
        per = Counter(r["date"][:7] for r in abby if r["date"])
        print("  by month: " + "  ".join(f"{m}={n}" for m, n in sorted(per.items())))

    # ---- the important part: what ARE the non-matching calls?
    rule(f"'OTHER' BUCKET - {args.show_other} SAMPLES")
    other = [r for r in records if r["label"] == "other"]
    other.sort(key=lambda r: -(r["duration"] or 0))
    print(f"  {len(other)} calls did not match. Longest first:\n")
    for r in other[:args.show_other]:
        fired = ",".join(k for k in ("brand", "timeofday", "selfintro", "whocalling",
                                     "lastname", "spellback", "repstyle") if r["signals"][k])
        print(f"  [{r['date']}] {r['duration']}s  {r['turns']}t  name={r['name']}  "
              f"fired=[{fired or 'none'}]")
        print(f"      {r['opening'][:160]}\n")

    if labels.get("rep"):
        rule("'REP' BUCKET - 6 SAMPLES")
        for r in [x for x in records if x["label"] == "rep"][:6]:
            print(f"  [{r['date']}] {r['duration']}s  {r['opening'][:150]}\n")

    out = RAW / "classified_v2.json"
    out.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"\n  saved -> {out}")

    if args.dump_abby:
        CORPUS.mkdir(parents=True, exist_ok=True)
        ids = [r["id"] for r in abby]
        (CORPUS / "abby_corpus.txt").write_text("\n".join(ids), encoding="utf-8")
        # freeze 20 for evaluation, evenly spread across the date range
        abby_sorted = sorted(abby, key=lambda r: r["date"])
        step = max(1, len(abby_sorted) // 20)
        hold = [abby_sorted[i * step]["id"] for i in range(20) if i * step < len(abby_sorted)]
        (CORPUS / "holdout.txt").write_text("\n".join(hold), encoding="utf-8")
        print(f"  wrote {len(ids)} ids -> {CORPUS/'abby_corpus.txt'}")
        print(f"  froze {len(hold)} ids -> {CORPUS/'holdout.txt'}  (never mine these)")

    rule("READ THE 'OTHER' SAMPLES ABOVE")
    print("  Look for: are they garbled Abby calls, Shield reps, outbound,")
    print("  wrong numbers, or existing customers? That decides whether they")
    print("  join the corpus, form a second corpus, or get dropped.")


if __name__ == "__main__":
    main()
