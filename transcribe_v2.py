#!/usr/bin/env python3
"""
Deepgram transcription v2 - Shield Funding voice agent project.

v1 fix: MULTI-SPEAKER CALLS.

v1 picked a single Deepgram speaker ID as "the agent" and labelled every
other speaker "caller". But calls that pass between two receptionists get
three speaker IDs, so the second receptionist was mislabelled as the
caller - putting agent phrasing into the caller's column and corrupting
the mining input.

Real example from the test batch:
    agent:  Good morning. Shield Funding. This is Trinetta...
    caller: morning. Shield Funding. This is Jasmine...   <- WRONG

v2 scores EVERY speaker ID across the WHOLE transcript and labels any
speaker showing receptionist markers as an agent. Also records how many
distinct speakers Deepgram found, so multi-agent calls are visible.

Runs ON THE SERVER. Stdlib only.

Usage:
    python3 transcribe_v2.py --test
    python3 transcribe_v2.py --workers 5
    python3 transcribe_v2.py --redo      # re-transcribe files done by v1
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

DG_URL = "https://api.deepgram.com/v1/listen"
DG_PARAMS = {
    "model": "nova-3", "diarize": "true", "utterances": "true",
    "smart_format": "true", "punctuate": "true", "language": "en",
}

AUDIO = Path("/opt/shield/recordings")
OUT = Path("/opt/shield/transcripts")

# Markers that identify a receptionist. Tolerant of ASR garble.
BRAND = re.compile(r"shield\s*fund", re.I)
RECEPTIONIST = re.compile(
    r"may i ask who|who'?s calling|may i (please )?have your|"
    r"can you spell|spell (that|your|it)|this is \w+|my name is \w+|"
    r"let me gather|have your (company|telephone|phone|last)|"
    r"monthly revenue|business checking|amount (requested|you'?re requesting)|"
    r"get this over to|have (our|the) team|as in (alpha|bravo|delta|echo|frank|golf)",
    re.I,
)
AGENT_THRESHOLD = 4      # needs more than one weak signal

lock = Lock()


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


def transcribe(key, audio_bytes, timeout=300):
    url = DG_URL + "?" + urllib.parse.urlencode(DG_PARAMS)
    req = urllib.request.Request(
        url, data=audio_bytes, method="POST",
        headers={"Authorization": f"Token {key}", "Content-Type": "audio/mpeg"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            if e.code == 429 or e.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("deepgram retries exhausted")


def identify_agents(utterances):
    """
    Score every speaker across the whole call. Returns the set of speaker
    IDs that behave like receptionists - plural, because calls handed
    between two receptionists produce two agent speakers.
    """
    scores = defaultdict(int)
    first_speaker = None

    for u in utterances:
        spk = u.get("speaker")
        text = u.get("transcript") or ""
        if spk is None:
            continue
        if first_speaker is None:
            first_speaker = spk
        if BRAND.search(text):
            scores[spk] += 3
        if RECEPTIONIST.search(text):
            scores[spk] += 2

    agents = {spk for spk, s in scores.items() if s >= AGENT_THRESHOLD}

    if not agents:
        # nobody cleared the bar - fall back to the best scorer, then to
        # whoever opened the call
        if scores:
            agents = {max(scores, key=scores.get)}
        elif first_speaker is not None:
            agents = {first_speaker}

    # sanity: if every speaker looks like an agent, keep only the top one
    all_speakers = {u.get("speaker") for u in utterances if u.get("speaker") is not None}
    if len(agents) >= len(all_speakers) and len(all_speakers) > 1:
        agents = {max(scores, key=scores.get)}

    return agents, dict(scores), len(all_speakers)


def normalize(call_id, dg):
    utts = (dg.get("results") or {}).get("utterances") or []
    if not utts:
        return None

    agents, scores, n_speakers = identify_agents(utts)

    turns = []
    for u in utts:
        text = (u.get("transcript") or "").strip()
        if not text:
            continue
        spk = u.get("speaker")
        turns.append({
            "speaker": "agent" if spk in agents else "caller",
            "text": text,
            "start_s": round(u.get("start", 0), 2),
            "dg_speaker": spk,
        })
    if not turns:
        return None

    meta = dg.get("metadata") or {}
    words = Counter()
    for t in turns:
        words[t["speaker"]] += len(t["text"].split())
    total = sum(words.values()) or 1
    balance = max(words.values()) / total

    flags = []
    if len({t["speaker"] for t in turns}) < 2:
        flags.append("single_speaker")
    if balance > 0.85:
        flags.append("speaker_imbalance")
    if len(turns) < 10:
        flags.append("very_short")
    if len(agents) > 1:
        flags.append("multi_agent")
    if n_speakers > 3:
        flags.append("many_speakers")

    return {
        "call_id": call_id,
        "source": "deepgram",
        "model": DG_PARAMS["model"],
        "duration_s": round(meta.get("duration", 0)),
        "turns": turns,
        "turn_count": len(turns),
        "n_speakers": n_speakers,
        "agent_speakers": sorted(agents),
        "speaker_scores": scores,
        "speaker_balance": round(balance, 3),
        "quality_flags": flags,
    }


def process(path, key, redo):
    cid = path.stem
    dest = OUT / f"{cid}.json"
    if dest.exists() and not redo:
        return cid, "skip", 0.0, 0
    try:
        audio = path.read_bytes()
        if len(audio) < 5000:
            return cid, "tiny_file", 0.0, 0
        rec = normalize(cid, transcribe(key, audio))
        if not rec:
            return cid, "no_utterances", 0.0, 0
        dest.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        return cid, "ok", rec["duration_s"] / 60.0, rec["n_speakers"]
    except Exception as e:
        return cid, f"error: {str(e)[:90]}", 0.0, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--redo", action="store_true",
                    help="re-transcribe files already done (fixes v1 output)")
    args = ap.parse_args()

    load_env()
    key = os.environ.get("DEEPGRAM_KEY")
    if not key:
        sys.exit("ERROR: DEEPGRAM_KEY not set in .env")
    if not AUDIO.exists():
        sys.exit(f"{AUDIO} not found")
    OUT.mkdir(parents=True, exist_ok=True)

    files = sorted(AUDIO.glob("*.mp3"))
    done = {p.stem for p in OUT.glob("*.json")}
    todo = files if args.redo else [f for f in files if f.stem not in done]

    if args.test:
        todo = todo[:5]
    elif args.limit:
        todo = todo[:args.limit]

    rule("DEEPGRAM TRANSCRIPTION v2")
    print(f"  recordings on disk:  {len(files)}")
    print(f"  already transcribed: {len(done)}")
    print(f"  to process:          {len(todo)}   (redo={args.redo})")
    print(f"  agent threshold:     {AGENT_THRESHOLD} (multi-agent aware)")

    if not todo:
        print("\n  nothing to do")
        return

    est = len(todo) * 3.7
    print(f"  cost estimate:       ~${est * 0.0043:.2f}\n")

    results, speakers = Counter(), Counter()
    minutes = 0.0
    t0 = time.time()
    n = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(process, f, key, args.redo): f for f in todo}
        for fut in as_completed(futs):
            cid, status, mins, nspk = fut.result()
            with lock:
                n += 1
                minutes += mins
                results["ok" if status == "ok" else status.split(":")[0]] += 1
                if nspk:
                    speakers[nspk] += 1
                if status.startswith("error"):
                    print(f"    {cid}: {status}")
                if n % 50 == 0 or n == len(todo):
                    rate = n / max(time.time() - t0, 1)
                    left = (len(todo) - n) / max(rate, 0.001) / 60
                    print(f"    {n}/{len(todo)}  ok={results['ok']}  "
                          f"{minutes:.0f} audio-min  ~{left:.0f} min left")

    rule("SUMMARY")
    for k, v in results.most_common():
        print(f"  {k:<20} {v:>6}")

    if speakers:
        print("\n  speakers detected per call:")
        for k in sorted(speakers):
            note = "  <- multi-receptionist calls" if k > 2 else ""
            print(f"    {k} speakers: {speakers[k]:>5}{note}")

    print(f"\n  audio transcribed: {minutes/60:.1f} hours")
    print(f"  estimated cost:    ${minutes * 0.0043:.2f}")
    print(f"  elapsed:           {(time.time()-t0)/60:.1f} min")
    total = len(list(OUT.glob('*.json')))
    print(f"  transcripts total: {total}/{len(files)}")
    if total < len(files):
        print("\n  Re-run to continue.")


if __name__ == "__main__":
    main()
