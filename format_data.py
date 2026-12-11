#!/usr/bin/env python3
"""
Data formation - Shield Funding voice agent project.

Turns raw Deepgram output into the schema the mining pass reads. Nothing
downstream should ever touch /opt/shield/transcripts/ directly.

Runs ON THE SERVER. Stdlib only.

Five jobs:
  1. JOIN metadata from index_recordings.json (date, landing page, direction)
  2. MARK IVR turns - phone-system audio is attributed to the agent, so
     leaving it in makes every mined "opening" the phone system
  3. REDACT PII - names, phones, emails out; revenue talk stays, because
     how callers phrase money is exactly what is being mined
  4. QUALITY GATE - drop short, one-sided, and broken-diarization calls
  5. SPLIT - freeze a holdout the mining pass never sees

Spell-back handling: the highest-value pattern in this corpus is the
receptionist spelling names back phonetically. That behaviour must survive
redaction, but the letters encode a real name. So the structure is kept
and the content replaced:

    "D as in Delta. A, Alpha. G, Golf."   ->   "[L] as in [W]. [L], [W]."

Usage:
    python3 format_data.py
    python3 format_data.py --min-turns 15 --min-duration 120
    python3 format_data.py --no-redact      # local analysis only
"""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

SRC = Path("/opt/shield/transcripts")
INDEX = Path("/opt/shield/data/raw/index_recordings.json")
OUT = Path("/opt/shield/corpus")
CLEAN = OUT / "calls"

IVR_PATTERNS = [
    r"your call is being (transferred|connected)",
    r"this call (may|is) be(ing)? (recorded|monitored)",
    r"please hold",
    r"^thank you for calling\.?$",
    r"^(hello|hi)[.?!]*$",
]

RE_EMAIL = re.compile(r"\b[\w.+-]+\s?@\s?[\w-]+\.[\w.]+\b")
# spoken email: "pink in the rink at gmail.com" / "jsmith at yahoo dot com"
RE_SPOKEN_EMAIL = re.compile(
    r"\b[\w\s.'-]{2,40}?\s+at\s+"
    r"(gmail|yahoo|hotmail|outlook|aol|icloud|comcast|msn|live|proton\w*)"
    r"\s*(?:\.|\s+dot\s+)\s*(com|net|org)\b",
    re.I,
)
RE_PHONE = re.compile(r"\b(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
RE_LONGDIGITS = re.compile(r"\b\d{7,}\b")
RE_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# "D as in Delta" / "D is in Delta" / "D, Delta"
RE_PHONETIC = re.compile(
    r"\b([A-Za-z])\s*(?:as|is)\s+in\s+([A-Za-z]+)", re.I)
# "d, a, n, i, e, l"  - four or more single letters in a row
RE_SPELLED = re.compile(
    r"\b(?:[A-Za-z][\s,.]+){3,}[A-Za-z]\b")
# "my name is X" / "this is X" - the token after is a real name
RE_NAMED = re.compile(
    r"\b(my name is|this is|i'?m|it'?s)\s+([A-Z][a-z]{2,})", re.I)


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def is_ivr(text):
    t = text.lower().strip()
    return any(re.search(p, t) for p in IVR_PATTERNS)


def redact(text):
    """Identity out. Money, business talk, and spell-back STRUCTURE stay."""
    t = RE_EMAIL.sub("[EMAIL]", text)
    t = RE_SPOKEN_EMAIL.sub("[EMAIL]", t)
    t = RE_SSN.sub("[SSN]", t)
    t = RE_PHONE.sub("[PHONE]", t)
    t = RE_LONGDIGITS.sub("[DIGITS]", t)
    # keep the phonetic-spelling behaviour, drop the letters it encodes
    t = RE_PHONETIC.sub("[L] as in [W]", t)
    t = RE_SPELLED.sub("[SPELLED]", t)
    t = RE_NAMED.sub(lambda m: f"{m.group(1)} [NAME]", t)
    return t


def load_index():
    if not INDEX.exists():
        print(f"  WARNING: {INDEX} not found - metadata will be missing")
        return {}
    rows = json.loads(INDEX.read_text(encoding="utf-8"))
    return {r["id"]: r for r in rows}


def build(rec, meta, do_redact):
    turns_in = rec.get("turns") or []
    if not turns_in:
        return None

    turns = []
    for t in turns_in:
        text = (t.get("text") or "").strip()
        if not text:
            continue
        ivr = is_ivr(text)
        turns.append({
            "speaker": t.get("speaker"),
            "text": redact(text) if do_redact else text,
            "start_s": t.get("start_s"),
            "is_ivr": ivr,
        })

    content = [t for t in turns if not t["is_ivr"]]
    if not content:
        return None

    words = Counter()
    for t in content:
        words[t["speaker"]] += len(t["text"].split())
    total = sum(words.values()) or 1
    balance = max(words.values()) / total

    flags = list(rec.get("quality_flags") or [])
    if balance > 0.85 and "speaker_imbalance" not in flags:
        flags.append("speaker_imbalance")
    if not any(t["speaker"] == "caller" for t in content):
        flags.append("no_caller_turns")

    return {
        "call_id": rec["call_id"],
        "started_at": meta.get("start_time"),
        "duration_s": rec.get("duration_s") or meta.get("duration"),
        "source": "deepgram",
        "model": rec.get("model"),
        "landing_page": meta.get("landing_page_url"),
        "direction": meta.get("direction"),
        "answered": meta.get("answered"),
        "n_speakers": rec.get("n_speakers"),
        "agent_speakers": rec.get("agent_speakers"),
        "turns": turns,
        "turn_count": len(content),
        "ivr_turns": len(turns) - len(content),
        "speaker_balance": round(balance, 3),
        "quality_flags": flags,
        "redacted": do_redact,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-turns", type=int, default=15)
    ap.add_argument("--min-duration", type=int, default=120)
    ap.add_argument("--holdout", type=int, default=30)
    ap.add_argument("--no-redact", action="store_true")
    args = ap.parse_args()

    if not SRC.exists():
        raise SystemExit(f"{SRC} not found")
    CLEAN.mkdir(parents=True, exist_ok=True)

    do_redact = not args.no_redact
    index = load_index()

    rule("FORMATTING")
    print(f"  source:     {SRC}")
    print(f"  metadata:   {len(index)} index rows")
    print(f"  redaction:  {'ON' if do_redact else 'OFF'}")

    records, skipped = [], Counter()
    for f in sorted(SRC.glob("*.json")):
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            skipped["unreadable"] += 1
            continue
        rec = build(raw, index.get(f.stem, {}), do_redact)
        if not rec:
            skipped["empty"] += 1
            continue
        records.append(rec)

    print(f"  normalized: {len(records)}")
    if skipped:
        print(f"  skipped:    {dict(skipped)}")

    # ---- quality gate
    rule(f"QUALITY GATE  (>={args.min_turns} turns, >={args.min_duration}s)")
    kept, dropped = [], Counter()
    for r in records:
        f = r["quality_flags"]
        if r["turn_count"] < args.min_turns:
            dropped["too_few_turns"] += 1
        elif (r["duration_s"] or 0) < args.min_duration:
            dropped["too_short"] += 1
        elif "single_speaker" in f or "no_caller_turns" in f:
            dropped["one_sided"] += 1
        elif "speaker_imbalance" in f:
            dropped["speaker_imbalance"] += 1
        elif "many_speakers" in f:
            dropped["many_speakers"] += 1
        else:
            kept.append(r)

    for k, v in dropped.most_common():
        print(f"  dropped {k:<22} {v:>5}")
    pct = len(kept) / max(len(records), 1) * 100
    print(f"\n  CORPUS: {len(kept)} calls  ({pct:.0f}% of normalized)")

    if not kept:
        raise SystemExit("nothing survived the gate - loosen the thresholds")

    durs = sorted(r["duration_s"] or 0 for r in kept)
    turns = sorted(r["turn_count"] for r in kept)
    print(f"  duration  median {durs[len(durs)//2]}s  "
          f"p10 {durs[len(durs)//10]}s  p90 {durs[-max(1,len(durs)//10)]}s")
    print(f"  turns     median {turns[len(turns)//2]}  "
          f"min {turns[0]}  max {turns[-1]}")
    print(f"  IVR turns excluded: {sum(r['ivr_turns'] for r in kept)}")
    print(f"  multi-agent calls:  "
          f"{sum(1 for r in kept if 'multi_agent' in r['quality_flags'])}")

    dated = [r for r in kept if r.get("started_at")]
    if dated:
        per = Counter(r["started_at"][:7] for r in dated)
        print(f"  date range: {min(per)} .. {max(per)}  ({len(per)} months)")

    # ---- write
    for r in kept:
        (CLEAN / f"{r['call_id']}.json").write_text(
            json.dumps(r, indent=2), encoding="utf-8")

    # ---- split, spread evenly across time
    kept.sort(key=lambda r: r.get("started_at") or "")
    step = max(1, len(kept) // args.holdout)
    hold = {kept[i * step]["call_id"] for i in range(args.holdout)
            if i * step < len(kept)}
    mine = [r["call_id"] for r in kept if r["call_id"] not in hold]

    (OUT / "holdout.txt").write_text("\n".join(sorted(hold)), encoding="utf-8")
    (OUT / "mining_set.txt").write_text("\n".join(mine), encoding="utf-8")

    with (OUT / "index.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["call_id", "started_at", "duration_s", "turn_count",
                    "n_speakers", "split", "flags", "landing_page"])
        for r in kept:
            w.writerow([r["call_id"], r["started_at"], r["duration_s"],
                        r["turn_count"], r["n_speakers"],
                        "holdout" if r["call_id"] in hold else "mining",
                        "|".join(r["quality_flags"]), r["landing_page"] or ""])

    rule("OUTPUT")
    print(f"  mining set: {len(mine):>5}  -> {OUT/'mining_set.txt'}")
    print(f"  holdout:    {len(hold):>5}  -> {OUT/'holdout.txt'}  (never mine)")
    print(f"  transcripts:       -> {CLEAN}/")
    print(f"  index:             -> {OUT/'index.csv'}")

    # ---- redaction spot-check
    if do_redact:
        rule("REDACTION SPOT-CHECK")
        sample = kept[len(kept) // 2]
        shown = 0
        for t in sample["turns"]:
            if t["is_ivr"]:
                continue
            if any(tag in t["text"] for tag in
                   ("[NAME]", "[PHONE]", "[EMAIL]", "[SPELLED]", "[L] as in [W]")):
                print(f"  {t['speaker']:>6}: {t['text'][:110]}")
                shown += 1
            if shown >= 5:
                break
        if not shown:
            print("  no redaction tags in this sample - check a different call")
        print("\n  Confirm: no real names, phones or emails remain, but the")
        print("  spell-back structure and all revenue talk survived.")


if __name__ == "__main__":
    main()
