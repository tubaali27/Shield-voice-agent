#!/usr/bin/env python3
"""
Data formation v3 - Shield Funding voice agent project.

v1 UNDER-redacted: real surnames survived ("My name is [NAME] Yamtab").
v2 OVER-redacted: 4,276 "names" harvested, destroying the corpus -
    "Good afternoon. [NAME] Funding. This is [NAME]."
    "[NAME] sorry"  (was "I'm sorry")

v2's vocative pattern treated common words as names, and once a word was
on the list it was stripped everywhere.

v3 fixes both with one data-driven rule: DOCUMENT FREQUENCY.

    A real name appears in a handful of calls.
    A common word appears in nearly all of them.

    Yamtab      1 call    0.01%  -> name
    Jessica    34 calls   0.37%  -> name
    Business  4200 calls 45.3%   -> common word, leave alone
    Shield    9100 calls 98.2%   -> common word, leave alone

Anything above the threshold is not a name, whatever pattern matched it.
No hand-maintained word list to keep in sync.

Runs ON THE SERVER. Stdlib only.

Usage:
    python3 format_data_v3.py
    python3 format_data_v3.py --df-threshold 0.03   # stricter
    python3 format_data_v3.py --show-names 60
"""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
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
RE_SPOKEN_EMAIL = re.compile(
    r"\b[\w\s.'-]{2,40}?\s+at\s+"
    r"(gmail|yahoo|hotmail|outlook|aol|icloud|comcast|msn|live|proton\w*)"
    r"\s*(?:\.|\s+dot\s+)\s*(com|net|org)\b", re.I)
RE_PHONE = re.compile(r"\b(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
RE_LONGDIGITS = re.compile(r"\b\d{7,}\b")
RE_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
RE_PHONETIC = re.compile(r"\b([A-Za-z])\s*(?:as|is)\s+in\s+([A-Za-z]+)", re.I)
RE_SPELLED = re.compile(r"\b(?:[A-Za-z][\s,.]+){3,}[A-Za-z]\b")

# Only high-confidence introduction positions. The document-frequency
# filter cleans up whatever noise these let through.
# STRONG: explicit introductions. High confidence these are names.
HARVEST_STRONG = [
    re.compile(r"(?:this is|my name is)\s+"
               r"((?:[A-Z][a-z'’-]{2,}[\s,]*){1,3})", re.I),
    re.compile(r"\b(?:Mrs?\.?|Ms\.?|Miss)\s+([A-Z][a-z'’-]{2,})"),
    re.compile(r"\b([A-Z][a-z'’-]{2,})\s+speaking\b"),
    re.compile(r"\b(?:first|last)\s+name\s+is\s+([A-Z][a-z'’-]{2,})", re.I),
    re.compile(r"\bit'?s\s+([A-Z][a-z'’-]{2,})[,.]?\s+(?=[A-Za-z]\s*(?:as|is)\s+in)", re.I),
]

# WEAK: a capitalised word sitting next to a spelling sequence. Catches real
# surnames that were never introduced, but also catches ordinary words, so
# these need a much stricter frequency bar.
HARVEST_WEAK = [
    re.compile(r"\b([A-Z][a-z'’-]{2,})[,.]?\s+(?=(?:[A-Za-z][\s,.]+){3,})"),
    re.compile(r"\b([A-Z][a-z'’-]{2,})[,.]?\s+(?=[A-Za-z]\s*(?:as|is)\s+in\s)"),
]

# A candidate must look like a name: letters only, 3+ chars.
NAME_SHAPE = re.compile(r"^[A-Za-z][a-z'’-]{2,}$")


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def is_ivr(text):
    t = text.lower().strip()
    return any(re.search(p, t) for p in IVR_PATTERNS)


def harvest(text, strong_bag, weak_bag):
    for pats, bag in ((HARVEST_STRONG, strong_bag), (HARVEST_WEAK, weak_bag)):
      for pat in pats:
        for m in pat.finditer(text):
            for tok in m.group(1).split():
                tok = tok.strip(".,'’-\"")
                if NAME_SHAPE.match(tok) and tok[0].isupper():
                    bag.add(tok)


def build_name_regex(names):
    if not names:
        return None
    ordered = sorted(names, key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(re.escape(n) for n in ordered) + r")\b")


def redact(text, name_re):
    t = RE_EMAIL.sub("[EMAIL]", text)
    t = RE_SPOKEN_EMAIL.sub("[EMAIL]", t)
    t = RE_SSN.sub("[SSN]", t)
    t = RE_PHONE.sub("[PHONE]", t)
    t = RE_LONGDIGITS.sub("[DIGITS]", t)
    if name_re:
        t = name_re.sub("[NAME]", t)
    t = RE_PHONETIC.sub("[L] as in [W]", t)
    t = RE_SPELLED.sub("[SPELLED]", t)
    return t


def load_index():
    if not INDEX.exists():
        print(f"  WARNING: {INDEX} missing")
        return {}
    return {r["id"]: r for r in json.loads(INDEX.read_text(encoding="utf-8"))}


def build(rec, meta, name_re, do_redact):
    turns_in = rec.get("turns") or []
    if not turns_in:
        return None

    turns = []
    for t in turns_in:
        text = (t.get("text") or "").strip()
        if not text:
            continue
        turns.append({
            "speaker": t.get("speaker"),
            "text": redact(text, name_re) if do_redact else text,
            "start_s": t.get("start_s"),
            "is_ivr": is_ivr(text),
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
        "landing_page": meta.get("landing_page_url"),
        "n_speakers": rec.get("n_speakers"),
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
    ap.add_argument("--weak-threshold", type=float, default=0.005,
                    help="frequency bar for spelling-adjacent candidates")
    ap.add_argument("--df-threshold", type=float, default=0.15,
                    help="candidates in more than this fraction of calls are not names")
    ap.add_argument("--show-names", type=int, default=40)
    ap.add_argument("--no-redact", action="store_true")
    args = ap.parse_args()

    if not SRC.exists():
        raise SystemExit(f"{SRC} not found")
    CLEAN.mkdir(parents=True, exist_ok=True)

    do_redact = not args.no_redact
    files = sorted(SRC.glob("*.json"))
    print(f"transcripts on disk: {len(files)}")

    name_re = None
    if do_redact:
        # ---- pass 1a: candidates from introduction positions
        rule("PASS 1a - HARVEST CANDIDATES")
        strong, weak = set(), set()
        texts = {}
        for f in files:
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            joined = " ".join((t.get("text") or "") for t in raw.get("turns") or [])
            texts[f.stem] = joined
            harvest(joined, strong, weak)
        candidates = strong | weak
        print(f"  strong (introduced): {len(strong)}")
        print(f"  weak (spelling-adjacent only): {len(weak - strong)}")
        print(f"  candidates total: {len(candidates)}")

        # ---- pass 1b: how many calls does each candidate appear in?
        rule("PASS 1b - DOCUMENT FREQUENCY FILTER")
        df = Counter()
        word_re = {c: re.compile(rf"\b{re.escape(c)}\b") for c in candidates}
        for joined in texts.values():
            present = {c for c, rx in word_re.items() if rx.search(joined)}
            df.update(present)

        n = max(len(texts), 1)
        cutoff = args.df_threshold
        weak_only = weak - strong
        names = {c for c in candidates
                 if df[c] / n <= (cutoff if c in strong else args.weak_threshold)}
        common = sorted(((df[c] / n, c) for c in candidates if c not in names),
                        reverse=True)

        print(f"  strong candidates kept if df <= {cutoff:.0%}")
        print(f"  weak-only candidates kept if df <= {args.weak_threshold:.1%}")
        print(f"  (a weak-only word in {args.weak_threshold:.1%}+ of calls is "
              f"ordinary English, not a name)")
        print(f"  kept as names:      {len(names)}")
        print(f"  rejected as common: {len(common)}")
        if common:
            print("\n  rejected (correctly NOT redacted):")
            for frac, c in common[:25]:
                print(f"    {c:<16} {frac:>7.1%}")

        top = sorted(((df[c], c) for c in names), reverse=True)[:args.show_names]
        print("\n  most frequent real names (receptionists):")
        print("    " + ", ".join(f"{c}({d})" for d, c in top[:20]))

        (OUT / "harvested_names.txt").parent.mkdir(parents=True, exist_ok=True)
        (OUT / "harvested_names.txt").write_text(
            "\n".join(f"{c}\t{df[c]}\t{df[c]/n:.4f}"
                      for _, c in sorted(((df[x], x) for x in names), reverse=True)),
            encoding="utf-8")
        name_re = build_name_regex(names)

    # ---- pass 2
    rule("PASS 2 - FORMATTING")
    index = load_index()
    records, skipped = [], Counter()
    for f in files:
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            skipped["unreadable"] += 1
            continue
        rec = build(raw, index.get(f.stem, {}), name_re, do_redact)
        if not rec:
            skipped["empty"] += 1
            continue
        records.append(rec)
    print(f"  normalized: {len(records)}   skipped: {dict(skipped)}")

    rule(f"QUALITY GATE  (>={args.min_turns} turns, >={args.min_duration}s)")
    kept, dropped = [], Counter()
    for r in records:
        fl = r["quality_flags"]
        if r["turn_count"] < args.min_turns:
            dropped["too_few_turns"] += 1
        elif (r["duration_s"] or 0) < args.min_duration:
            dropped["too_short"] += 1
        elif "single_speaker" in fl or "no_caller_turns" in fl:
            dropped["one_sided"] += 1
        elif "speaker_imbalance" in fl:
            dropped["speaker_imbalance"] += 1
        elif "many_speakers" in fl:
            dropped["many_speakers"] += 1
        else:
            kept.append(r)
    for k, v in dropped.most_common():
        print(f"  dropped {k:<22} {v:>5}")
    print(f"\n  CORPUS: {len(kept)} calls")

    if not kept:
        raise SystemExit("nothing survived")

    for r in kept:
        (CLEAN / f"{r['call_id']}.json").write_text(
            json.dumps(r, indent=2), encoding="utf-8")

    kept.sort(key=lambda r: r.get("started_at") or "")
    step = max(1, len(kept) // args.holdout)
    hold = {kept[i * step]["call_id"] for i in range(args.holdout)
            if i * step < len(kept)}
    mine = [r["call_id"] for r in kept if r["call_id"] not in hold]
    (OUT / "holdout.txt").write_text("\n".join(sorted(hold)), encoding="utf-8")
    (OUT / "mining_set.txt").write_text("\n".join(mine), encoding="utf-8")

    with (OUT / "index.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["call_id", "started_at", "duration_s", "turn_count", "split"])
        for r in kept:
            w.writerow([r["call_id"], r["started_at"], r["duration_s"],
                        r["turn_count"],
                        "holdout" if r["call_id"] in hold else "mining"])

    rule("OUTPUT")
    print(f"  mining set: {len(mine):>5}")
    print(f"  holdout:    {len(hold):>5}")
    print(f"  -> {CLEAN}/")

    if do_redact:
        rule("SPOT-CHECK")
        for r in (kept[len(kept)//3], kept[len(kept)//2]):
            print(f"\n  --- {r['call_id'][:22]} ---")
            shown = 0
            for t in r["turns"]:
                if t["is_ivr"]:
                    continue
                print(f"  {t['speaker']:>6}: {t['text'][:105]}")
                shown += 1
                if shown >= 7:
                    break
        print("\n  Check BOTH directions:")
        print("   1. Any real name still visible?")
        print("   2. Is normal English intact? 'Shield Funding', 'Good afternoon',")
        print("      \"I'm sorry\" must NOT be [NAME].")


if __name__ == "__main__":
    main()
