#!/usr/bin/env python3
"""
Stage 5 normalization - Shield Funding voice agent project.

Turns raw CallRail JSON into the schema the mining pass reads. Nothing
downstream should ever touch data/raw/ again.

What it does:
  1. MERGES abby + other + rep buckets. Reading the 'other' samples showed
     they are all Abby calls whose greeting simply was not recorded - the
     transcript starts mid-intake. Dropping them would lose 11% of the
     corpus including the longest, richest calls.
  2. Strips IVR turns (marks, does not delete)
  3. Redacts PII from the copy that will be sent to the mining API
  4. Filters short / broken calls
  5. Freezes a 20-call holdout that mining never sees

Fully offline. Reads data/raw/calls/, writes data/interim/ and data/corpus/.

Usage:
    python normalize.py
    python normalize.py --min-turns 15 --min-duration 120
    python normalize.py --no-redact        # keep PII (local analysis only)
"""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

CALLS = Path("data/raw/calls")
INTERIM = Path("data/interim/transcripts")
CORPUS = Path("data/corpus")
CLASSIFIED = Path("data/raw/classified_v2.json")

IVR = [
    r"your call is being (transferred|connected)",
    r"this call (may|is) be(ing)? (recorded|monitored)",
    r"please hold",
    r"^thank you for calling\.?$",
]

# ---- PII redaction -----------------------------------------------------
# Names and emails carry no mining value and are the highest-risk fields.
# Revenue figures MUST survive - how callers phrase money is the point.

RE_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
RE_PHONE = re.compile(r"\b(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
RE_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
RE_SPELLED_EMAIL = re.compile(r"\b(?:[a-z][\s,.]+){4,}(?:at|@)\b", re.I)


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def is_ivr(p):
    pl = p.lower().strip()
    return any(re.search(x, pl) for x in IVR)


def redact(text, customer_name):
    """Remove identity, keep everything about money and business."""
    t = RE_EMAIL.sub("[EMAIL]", text)
    t = RE_SSN.sub("[SSN]", t)
    t = RE_PHONE.sub("[PHONE]", t)
    t = RE_SPELLED_EMAIL.sub("[SPELLED_EMAIL] at ", t)

    if customer_name:
        for part in str(customer_name).split():
            if len(part) > 2:
                t = re.sub(rf"\b{re.escape(part)}\b", "[NAME]", t, flags=re.I)
    return t


def speaker_balance(turns):
    """Fraction of words held by the dominant speaker. >0.85 means broken diarization."""
    counts = Counter()
    for t in turns:
        counts[t["speaker"]] += len(t["text"].split())
    total = sum(counts.values())
    return (max(counts.values()) / total) if total else 1.0


def normalize_one(detail, label, do_redact):
    raw = detail.get("conversational_transcript")
    if not raw:
        return None

    customer_name = detail.get("customer_name")
    turns, flags = [], []

    for t in raw:
        text = (t.get("phrase") or "").strip()
        if not text:
            continue
        turns.append({
            "speaker": t.get("speaker"),
            "text": redact(text, customer_name) if do_redact else text,
            "start_s": t.get("start"),
            "is_ivr": is_ivr(text),
        })

    content = [t for t in turns if not t["is_ivr"]]
    if not content:
        return None

    bal = speaker_balance(content)
    if bal > 0.85:
        flags.append("speaker_imbalance")
    if len(content) < 10:
        flags.append("very_short")
    if not any(t["speaker"] == "caller" for t in content):
        flags.append("no_caller_turns")

    idx = detail.get("_index_row") or {}
    return {
        "call_id": detail["id"],
        "started_at": detail.get("start_time"),
        "duration_s": detail.get("duration"),
        "source": "callrail",
        "agent_class": label,
        "landing_page": idx.get("landing_page_url"),
        "tracking_number": detail.get("tracking_phone_number"),
        "turns": turns,
        "turn_count": len(content),
        "ivr_turns": len(turns) - len(content),
        "speaker_balance": round(bal, 3),
        "call_summary": detail.get("call_summary"),
        "quality_flags": flags,
        "redacted": do_redact,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-turns", type=int, default=15)
    ap.add_argument("--min-duration", type=int, default=120)
    ap.add_argument("--holdout", type=int, default=20)
    ap.add_argument("--no-redact", action="store_true")
    args = ap.parse_args()

    if not CLASSIFIED.exists():
        raise SystemExit(f"{CLASSIFIED} not found - run classify_v2.py first")

    labels = {r["id"]: r["label"] for r in json.loads(CLASSIFIED.read_text(encoding="utf-8"))}
    do_redact = not args.no_redact

    rule("NORMALIZING")
    print(f"  PII redaction: {'ON' if do_redact else 'OFF'}")
    print("  merging abby + other + rep - the 'other' bucket is Abby calls")
    print("  whose opening was not captured, not a different call type\n")

    INTERIM.mkdir(parents=True, exist_ok=True)
    records, skipped = [], Counter()

    for f in sorted(CALLS.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        n = normalize_one(d, labels.get(d["id"], "unknown"), do_redact)
        if not n:
            skipped["no_transcript"] += 1
            continue
        (INTERIM / f"{n['call_id']}.json").write_text(
            json.dumps(n, indent=2), encoding="utf-8")
        records.append(n)

    print(f"  normalized: {len(records)}   skipped: {dict(skipped)}")

    # ---- quality gate
    rule(f"QUALITY GATE  (>= {args.min_turns} turns, >= {args.min_duration}s)")
    kept, dropped = [], Counter()
    for r in records:
        if r["turn_count"] < args.min_turns:
            dropped["too_few_turns"] += 1
        elif (r["duration_s"] or 0) < args.min_duration:
            dropped["too_short"] += 1
        elif "speaker_imbalance" in r["quality_flags"]:
            dropped["speaker_imbalance"] += 1
        elif "no_caller_turns" in r["quality_flags"]:
            dropped["no_caller"] += 1
        else:
            kept.append(r)

    for k, v in dropped.most_common():
        print(f"  dropped {k:<20} {v:>4}")
    print(f"\n  MINING CORPUS: {len(kept)} calls")

    durs = sorted(r["duration_s"] or 0 for r in kept)
    turns = sorted(r["turn_count"] for r in kept)
    print(f"  duration  median {durs[len(durs)//2]}s   p10 {durs[len(durs)//10]}s   "
          f"p90 {durs[-max(1,len(durs)//10)]}s")
    print(f"  turns     median {turns[len(turns)//2]}   min {turns[0]}   max {turns[-1]}")

    ivr = sum(r["ivr_turns"] for r in kept)
    print(f"  IVR turns marked and excluded from content: {ivr}")

    per = Counter((r["started_at"] or "")[:7] for r in kept)
    print("  by month: " + "  ".join(f"{m}={n}" for m, n in sorted(per.items()) if m))

    # ---- holdout, spread evenly across the date range
    CORPUS.mkdir(parents=True, exist_ok=True)
    kept.sort(key=lambda r: r["started_at"] or "")
    step = max(1, len(kept) // args.holdout)
    hold_ids = {kept[i * step]["call_id"] for i in range(args.holdout) if i * step < len(kept)}
    mine_ids = [r["call_id"] for r in kept if r["call_id"] not in hold_ids]

    (CORPUS / "holdout.txt").write_text("\n".join(sorted(hold_ids)), encoding="utf-8")
    (CORPUS / "mining_set.txt").write_text("\n".join(mine_ids), encoding="utf-8")

    with (CORPUS / "index.csv").open("w", encoding="utf-8") as fh:
        fh.write("call_id,started_at,duration_s,turn_count,agent_class,split,flags\n")
        for r in kept:
            split = "holdout" if r["call_id"] in hold_ids else "mining"
            fh.write(f"{r['call_id']},{r['started_at']},{r['duration_s']},"
                     f"{r['turn_count']},{r['agent_class']},{split},"
                     f"\"{'|'.join(r['quality_flags'])}\"\n")

    rule("SPLIT")
    print(f"  mining set: {len(mine_ids)}  -> {CORPUS/'mining_set.txt'}")
    print(f"  holdout:    {len(hold_ids)}  -> {CORPUS/'holdout.txt'}  (never mine these)")
    print(f"  index:            -> {CORPUS/'index.csv'}")
    print(f"  transcripts:      -> {INTERIM}/")

    rule("PART A COMPLETE")
    print("  Next: Part B mining. Estimated ~$15 on the Claude API for this corpus.")


if __name__ == "__main__":
    main()
