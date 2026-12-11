#!/usr/bin/env python3
"""
Mining pass 2 - aggregation.

Pass 1 produced one JSON per call. This clusters them into the handful of
patterns that actually go into the agent prompt, with frequencies so you
know which phrasing is primary and which is a fallback.

It also answers the question blocking Part C:

    Does Abby Connect warm transfer qualified callers, or take messages?

The master plan assumes warm transfer. Every transcript read by hand so far
ended in message-taking. This settles it across the whole mined set.

And it runs the SATURATION TEST: are new patterns still appearing as the
corpus grows, or has discovery flattened? That decides whether mining the
remaining calls is worth the money.

Fully offline. Reads /opt/shield/mined/.

Usage:
    python3 aggregate.py
    python3 aggregate.py --top 8
    python3 aggregate.py --field revenue --show 15
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

MINED = Path("/opt/shield/mined")
OUT = Path("/opt/shield/corpus/patterns.json")

FIELDS = ["first_name", "last_name", "company", "phone", "email", "revenue", "amount"]


def rule(t):
    print("\n" + "=" * 72)
    print(t)
    print("=" * 72)


def norm(s):
    """Loose key for clustering near-identical phrasings."""
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"\[(name|phone|email|spelled|l|w|digits)\]", "", s)
    s = re.sub(r"[^a-z\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # drop filler that varies call to call
    for f in ("please", "okay", "alright", "sure", "thank you", "and", "so", "um", "uh"):
        s = re.sub(rf"\b{f}\b", "", s)
    return re.sub(r"\s+", " ", s).strip()


def load():
    recs = []
    for f in sorted(MINED.glob("*.json")):
        try:
            recs.append(json.loads(f.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass
    return recs


def cluster(items, top):
    """Group by normalised key, return [(representative, count)]."""
    groups = defaultdict(list)
    for it in items:
        k = norm(it)
        if k and len(k) > 4:
            groups[k].append(it)
    ranked = sorted(groups.values(), key=len, reverse=True)
    out = []
    for g in ranked[:top]:
        rep = min(g, key=len)          # shortest = least ASR noise
        out.append((rep, len(g)))
    return out, len(groups)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=6)
    ap.add_argument("--field")
    ap.add_argument("--show", type=int, default=10)
    args = ap.parse_args()

    recs = load()
    if not recs:
        raise SystemExit(f"nothing in {MINED} - run mine.py first")

    rule(f"AGGREGATION - {len(recs)} MINED CALLS")

    # ---------- the Part C question
    rule("HOW CALLS END  (this decides Part C)")
    endings = Counter(r.get("ending") or "unknown" for r in recs)
    for k, v in endings.most_common():
        print(f"  {k:<18} {v:>4}  ({v/len(recs)*100:>4.0f}%)")

    transfers = endings.get("warm_transfer", 0)
    print()
    if transfers == 0:
        print("  NO WARM TRANSFERS AT ALL.")
        print("  The plan's Part C assumes live transfer. Abby takes messages.")
        print("  The AI agent should do the same: capture, then notify sales.")
    elif transfers / len(recs) < 0.15:
        print(f"  Warm transfer is rare ({transfers/len(recs)*100:.0f}%).")
        print("  Message-taking is the primary path; transfer is the exception.")
    else:
        print(f"  Warm transfer happens in {transfers/len(recs)*100:.0f}% of calls.")

    # ---------- qualification
    rule("QUALIFICATION")
    for k, v in Counter(r.get("caller_qualified") or "unknown"
                        for r in recs).most_common():
        print(f"  {k:<12} {v:>4}  ({v/len(recs)*100:>4.0f}%)")

    reasons = Counter(r.get("qualification_reason") for r in recs
                      if r.get("qualification_reason"))
    if reasons:
        print("\n  reasons given:")
        for k, v in reasons.most_common(8):
            print(f"    {v:>3}  {str(k)[:70]}")

    # ---------- gates
    rule("GATE QUESTIONS")
    for gate in ("personal_vs_business", "qualification"):
        vals = [r.get("gates", {}).get(gate) for r in recs]
        asked = sum(1 for v in vals if v)
        print(f"\n  {gate}: asked in {asked}/{len(recs)} calls "
              f"({asked/len(recs)*100:.0f}%)")
        top, n = cluster([v for v in vals if v], 3)
        for rep, c in top:
            print(f"    {c:>3}x  {rep[:95]}")

    # ---------- fields
    rule("FIELD PHRASINGS")
    order_counts = Counter()
    for r in recs:
        fo = r.get("field_order")
        if isinstance(fo, list) and fo:
            order_counts[tuple(fo)] += 1

    for f in FIELDS:
        vals, spelled = [], 0
        for r in recs:
            fd = (r.get("fields") or {}).get(f) or {}
            if fd.get("asked"):
                if fd.get("phrasing"):
                    vals.append(fd["phrasing"])
                if fd.get("spelled_back"):
                    spelled += 1
        asked = sum(1 for r in recs
                    if ((r.get("fields") or {}).get(f) or {}).get("asked"))
        top, n_groups = cluster(vals, args.top if not args.field else args.show)
        print(f"\n  {f.upper()}  asked {asked}/{len(recs)} "
              f"({asked/len(recs)*100:.0f}%)   spelled back {spelled}x   "
              f"{n_groups} distinct phrasings")
        if args.field and args.field != f:
            continue
        for rep, c in top:
            print(f"    {c:>3}x  {rep[:95]}")

    if order_counts:
        rule("MOST COMMON FIELD ORDER")
        for order, c in order_counts.most_common(4):
            print(f"  {c:>3}x  {' -> '.join(order)}")

    # ---------- objections
    rule("OBJECTIONS  (knowledge base input)")
    by_type = defaultdict(list)
    for r in recs:
        for o in r.get("objections") or []:
            if isinstance(o, dict) and o.get("agent_response"):
                by_type[o.get("type") or "other"].append(o)
    total_obj = sum(len(v) for v in by_type.values())
    print(f"  {total_obj} objections across {len(recs)} calls "
          f"({total_obj/len(recs):.1f} per call)\n")
    for t, items in sorted(by_type.items(), key=lambda x: -len(x[1])):
        print(f"  {t.upper()}  ({len(items)})")
        top, _ = cluster([o["agent_response"] for o in items], 3)
        for rep, c in top:
            print(f"    {c:>3}x  {rep[:88]}")
        print()

    # ---------- deflections
    rule("DEFLECTIONS  (guardrail language)")
    defl = [d for r in recs for d in (r.get("deflections") or []) if d]
    top, n = cluster(defl, 8)
    print(f"  {len(defl)} deflections, {n} distinct\n")
    for rep, c in top:
        print(f"    {c:>3}x  {rep[:88]}")

    # ---------- saturation
    rule("SATURATION TEST  (is more corpus worth mining?)")
    print(f"  {'calls':>7} {'greetings':>11} {'objections':>12} {'deflections':>13}")
    seen_g, seen_o, seen_d = set(), set(), set()
    marks = [n for n in (25, 50, 100, 200, 300, 500, 1000, 2000, 5000)
             if n <= len(recs)] or [len(recs)]
    prev = (0, 0, 0)
    for i, r in enumerate(recs, 1):
        if r.get("greeting"):
            seen_g.add(norm(r["greeting"]))
        for o in r.get("objections") or []:
            if isinstance(o, dict) and o.get("agent_response"):
                seen_o.add(norm(o["agent_response"]))
        for d in r.get("deflections") or []:
            seen_d.add(norm(d))
        if i in marks:
            cur = (len(seen_g), len(seen_o), len(seen_d))
            delta = tuple(c - p for c, p in zip(cur, prev))
            print(f"  {i:>7} {cur[0]:>7} (+{delta[0]:<2}) {cur[1]:>8} (+{delta[1]:<2})"
                  f" {cur[2]:>9} (+{delta[2]:<2})")
            prev = cur

    print("\n  If the (+N) numbers are still large at the last row, more calls")
    print("  will keep yielding new material. If they have collapsed, the")
    print("  corpus is saturated and mining the rest adds little.")

    # ---------- notable
    notable = [r["notable"] for r in recs if r.get("notable")]
    if notable:
        rule("NOTABLE OBSERVATIONS  (sample)")
        for nb in notable[:12]:
            print(f"  - {str(nb)[:100]}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "calls_mined": len(recs),
        "endings": dict(endings),
        "qualification": dict(Counter(r.get("caller_qualified") for r in recs)),
        "objection_types": {k: len(v) for k, v in by_type.items()},
    }, indent=2), encoding="utf-8")
    print(f"\n  summary -> {OUT}")


if __name__ == "__main__":
    main()
