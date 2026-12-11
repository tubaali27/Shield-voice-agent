#!/usr/bin/env python3
"""
Deepgram transcription - Shield Funding voice agent project.

Transcribes the archived MP3s that CallRail never transcribed. Conversation
Intelligence was activated 2026-06-01, so everything before that date has
audio only.

Runs ON THE SERVER, where the recordings live. Stdlib only - no pip install.

Output is normalized to the SAME schema CallRail produces, so downstream
mining code cannot tell which source a transcript came from:

    {"call_id", "turns": [{"speaker": "agent"|"caller", "text", "start_s"}], ...}

Speaker mapping: Deepgram labels speakers 0 and 1, not agent and caller.
This script infers the agent as whoever says "Shield Funding" or speaks
first - the greeting in this corpus is highly consistent, so that holds.

.env additions:
    DEEPGRAM_KEY=...

Usage:
    python3 transcribe.py --test          # 5 files, verify the pipeline
    python3 transcribe.py                 # everything not yet done
    python3 transcribe.py --workers 8     # more concurrency
    python3 transcribe.py --limit 500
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

DG_URL = "https://api.deepgram.com/v1/listen"
DG_PARAMS = {
    "model": "nova-3",
    "diarize": "true",
    "utterances": "true",
    "smart_format": "true",
    "punctuate": "true",
    "language": "en",
}

AUDIO = Path("/opt/shield/recordings")
OUT = Path("/opt/shield/transcripts")
STATE = Path("/opt/shield/transcribe_state.json")

BRAND = re.compile(r"shield\s*fund", re.I)
RECEPTIONIST = re.compile(r"may i ask who|who'?s calling|may i have your|this is \w+", re.I)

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


# ------------------------------------------------------------------ deepgram

def transcribe(key, audio_bytes, timeout=300):
    url = DG_URL + "?" + urllib.parse.urlencode(DG_PARAMS)
    req = urllib.request.Request(
        url, data=audio_bytes, method="POST",
        headers={"Authorization": f"Token {key}", "Content-Type": "audio/mpeg"},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            if e.code == 429 or e.code >= 500:
                wait = 5 * (attempt + 1)
                time.sleep(wait)
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except urllib.error.URLError as e:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("deepgram retries exhausted")


def identify_agent(utterances):
    """Deepgram gives speaker 0/1. Work out which one is the receptionist."""
    scores = Counter()
    for u in utterances[:14]:
        spk, text = u.get("speaker"), u.get("transcript", "")
        if spk is None:
            continue
        if BRAND.search(text):
            scores[spk] += 3
        if RECEPTIONIST.search(text):
            scores[spk] += 2
    if scores:
        return scores.most_common(1)[0][0]
    # fallback: whoever opens the call
    return utterances[0].get("speaker") if utterances else 0


def normalize(call_id, dg, duration_hint=None):
    utts = (dg.get("results") or {}).get("utterances") or []
    if not utts:
        return None

    agent_spk = identify_agent(utts)
    turns = []
    for u in utts:
        text = (u.get("transcript") or "").strip()
        if not text:
            continue
        turns.append({
            "speaker": "agent" if u.get("speaker") == agent_spk else "caller",
            "text": text,
            "start_s": round(u.get("start", 0), 2),
        })

    if not turns:
        return None

    meta = dg.get("metadata") or {}
    speakers = {t["speaker"] for t in turns}
    words = Counter()
    for t in turns:
        words[t["speaker"]] += len(t["text"].split())
    total = sum(words.values()) or 1
    balance = max(words.values()) / total

    return {
        "call_id": call_id,
        "source": "deepgram",
        "model": DG_PARAMS["model"],
        "duration_s": round(meta.get("duration", duration_hint or 0)),
        "turns": turns,
        "turn_count": len(turns),
        "speaker_balance": round(balance, 3),
        "quality_flags": (
            (["single_speaker"] if len(speakers) < 2 else [])
            + (["speaker_imbalance"] if balance > 0.85 else [])
            + (["very_short"] if len(turns) < 10 else [])
        ),
    }


# ---------------------------------------------------------------------- work

def process(path, key):
    cid = path.stem
    dest = OUT / f"{cid}.json"
    if dest.exists():
        return cid, "skip", 0.0

    try:
        audio = path.read_bytes()
        if len(audio) < 5000:
            return cid, "tiny_file", 0.0

        dg = transcribe(key, audio)
        rec = normalize(cid, dg)
        if not rec:
            return cid, "no_utterances", 0.0

        dest.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        return cid, "ok", rec["duration_s"] / 60.0

    except Exception as e:
        return cid, f"error: {str(e)[:90]}", 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=5)
    args = ap.parse_args()

    load_env()
    key = os.environ.get("DEEPGRAM_KEY")
    if not key:
        sys.exit("ERROR: DEEPGRAM_KEY not set in .env\n"
                 "  Get one free at https://console.deepgram.com")

    if not AUDIO.exists():
        sys.exit(f"{AUDIO} not found")
    OUT.mkdir(parents=True, exist_ok=True)

    files = sorted(AUDIO.glob("*.mp3"))
    done = {p.stem for p in OUT.glob("*.json")}
    todo = [f for f in files if f.stem not in done]

    if args.test:
        todo = todo[:5]
    elif args.limit:
        todo = todo[:args.limit]

    rule("DEEPGRAM TRANSCRIPTION")
    print(f"  recordings on disk:  {len(files)}")
    print(f"  already transcribed: {len(done)}")
    print(f"  to process:          {len(todo)}")
    print(f"  workers:             {args.workers}")

    if not todo:
        print("\n  nothing to do")
        return

    est_min = len(todo) * 3.7
    print(f"  audio estimate:      ~{est_min/60:.0f} hours")
    print(f"  cost estimate:       ~${est_min * 0.0043:.2f}  "
          f"(Deepgram gives $200 free credit)\n")

    results = Counter()
    minutes = 0.0
    t0 = time.time()
    n = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process, f, key): f for f in todo}
        for fut in as_completed(futures):
            cid, status, mins = fut.result()
            with lock:
                n += 1
                minutes += mins
                results["ok" if status == "ok" else status.split(":")[0]] += 1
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
    print(f"\n  audio transcribed: {minutes/60:.1f} hours")
    print(f"  estimated cost:    ${minutes * 0.0043:.2f}")
    print(f"  elapsed:           {(time.time()-t0)/60:.1f} min")
    print(f"  output:            {OUT}")

    total_done = len(list(OUT.glob('*.json')))
    print(f"\n  transcripts total: {total_done}/{len(files)}")
    if total_done < len(files):
        print("  Re-run to continue - it skips what is already done.")


if __name__ == "__main__":
    main()
