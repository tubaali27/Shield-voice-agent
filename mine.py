#!/usr/bin/env python3
"""
Mining pass 1 - Shield Funding voice agent project.

Claude reads each formatted transcript and returns structured JSON: how the
receptionist opened, how each of the seven fields was asked, what gates were
applied, what objections came up and how they were handled, and how the call
ended.

This is NOT model training. The output feeds pass 2 (aggregation), which
clusters the patterns so the top few per field can go into the agent prompt.
A prompt holds 5-10 phrasings per field, so 4,000 calls and 300 calls yield
roughly the same prompt - the extra volume only helps with rare objections.

Start small and measure: run 100, count distinct patterns, run 300, count
again. When new patterns stop appearing, the corpus is sufficient.

Caching: results are keyed by call_id, so re-runs cost nothing for calls
already mined.

.env additions:
    ANTHROPIC_KEY=sk-ant-...

Usage:
    python3 mine.py --limit 5 --dry-run     # see the prompt, spend nothing
    python3 mine.py --limit 100             # ~$0.30 on Haiku
    python3 mine.py --limit 300
    python3 mine.py                         # whole mining set
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

API = "https://api.anthropic.com/v1/messages"
CORPUS = Path("/opt/shield/corpus")
CALLS = CORPUS / "calls"
MINED = Path("/opt/shield/mined")

MODELS = {
    "haiku": "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-5",
}

SYSTEM = """You extract structured observations from call-centre transcripts.

Context: Shield Funding is a US business lender. An answering service
(Abby Connect) handles inbound calls. Receptionists collect seven fields,
apply qualification gates, and route the caller. You are documenting how
they actually do it, so an AI agent can be built to do the same job.

Return ONLY a JSON object. No preamble, no markdown fences, no commentary.

Schema:
{
  "greeting": "the receptionist's opening line, verbatim, or null",
  "field_order": ["first_name","last_name","company","phone","email","revenue","amount"],
  "fields": {
    "first_name":  {"asked": true, "phrasing": "verbatim question", "spelled_back": true},
    "last_name":   {"asked": true, "phrasing": "...", "spelled_back": true},
    "company":     {"asked": true, "phrasing": "...", "spelled_back": false},
    "phone":       {"asked": true, "phrasing": "...", "spelled_back": true},
    "email":       {"asked": false, "phrasing": null, "spelled_back": false},
    "revenue":     {"asked": true, "phrasing": "...", "spelled_back": false},
    "amount":      {"asked": true, "phrasing": "...", "spelled_back": false}
  },
  "gates": {
    "personal_vs_business": "verbatim question, or null",
    "qualification": "verbatim question about revenue/checking account, or null"
  },
  "caller_qualified": "yes | no | unclear",
  "qualification_reason": "one short phrase, or null",
  "objections": [
    {"caller_said": "short paraphrase",
     "agent_response": "verbatim response",
     "type": "rate|legitimacy|process|eligibility|timing|other"}
  ],
  "ending": "warm_transfer | message_taken | sms_link | caller_hung_up | other",
  "ending_phrasing": "verbatim closing line, or null",
  "deflections": ["verbatim lines where the agent declined to answer something"],
  "notable": "anything a prompt author should know, or null"
}

Rules:
- Quote the agent verbatim. Do not clean up or paraphrase their wording.
- Transcripts come from imperfect speech recognition. If a line is garbled
  but the intent is clear, quote it as-is and note it in "notable".
- [NAME] [PHONE] [EMAIL] [SPELLED] [L] as in [W] are redaction placeholders.
  "[L] as in [W]" means the agent spelled something phonetically - treat
  that as spelled_back: true.
- Use null when something did not happen. Never invent.
- field_order lists only fields actually asked, in the order asked."""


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


def render(rec, max_turns=90):
    lines = []
    for t in rec["turns"]:
        if t.get("is_ivr"):
            continue
        lines.append(f"{t['speaker']}: {t['text']}")
        if len(lines) >= max_turns:
            lines.append("... (truncated)")
            break
    return "\n".join(lines)


def call_claude(key, model, transcript, timeout=180):
    body = json.dumps({
        "model": model,
        "max_tokens": 2000,
        "system": [{"type": "text", "text": SYSTEM,
                    "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user",
                      "content": f"Transcript:\n\n{transcript}\n\nReturn the JSON."}],
    }).encode()

    req = urllib.request.Request(
        API, data=body, method="POST",
        headers={"x-api-key": key,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})

    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            payload = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 500, 503, 529):
                time.sleep(min(60, 4 * (attempt + 1) ** 2))
                continue
            raise RuntimeError(f"HTTP {e.code}: {payload}")
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("retries exhausted")


def parse_json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def process(path, key, model):
    cid = path.stem
    dest = MINED / f"{cid}.json"
    if dest.exists():
        return cid, "skip", 0, 0
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        resp = call_claude(key, model, render(rec))
        text = "".join(b.get("text", "") for b in resp.get("content", [])
                       if b.get("type") == "text")
        data = parse_json(text)
        data["_call_id"] = cid
        data["_model"] = model
        dest.write_text(json.dumps(data, indent=2), encoding="utf-8")
        u = resp.get("usage", {})
        return cid, "ok", u.get("input_tokens", 0), u.get("output_tokens", 0)
    except Exception as e:
        return cid, f"error: {str(e)[:100]}", 0, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--model", default="haiku", choices=list(MODELS))
    ap.add_argument("--dry-run", action="store_true",
                    help="print one rendered transcript and exit, no API calls")
    args = ap.parse_args()

    load_env()
    if not CALLS.exists():
        sys.exit(f"{CALLS} not found - run format_data.py first")

    ids = []
    ms = CORPUS / "mining_set.txt"
    if ms.exists():
        ids = ms.read_text(encoding="utf-8").split()
    files = [CALLS / f"{i}.json" for i in ids] if ids else sorted(CALLS.glob("*.json"))
    files = [f for f in files if f.exists()]

    MINED.mkdir(parents=True, exist_ok=True)
    done = {p.stem for p in MINED.glob("*.json")}
    todo = [f for f in files if f.stem not in done]
    if args.limit:
        todo = todo[:args.limit]

    model = MODELS[args.model]

    rule("MINING PASS 1")
    print(f"  corpus:        {len(files)}")
    print(f"  already mined: {len(done)}")
    print(f"  this run:      {len(todo)}")
    print(f"  model:         {model}")

    if args.dry_run:
        if todo:
            rec = json.loads(todo[0].read_text(encoding="utf-8"))
            rule("WHAT CLAUDE WILL SEE")
            print(render(rec)[:2500])
            print("\n  (no API call made)")
        return

    key = os.environ.get("ANTHROPIC_KEY")
    if not key:
        sys.exit("ERROR: ANTHROPIC_KEY not set in .env\n"
                 "  Get one at https://console.anthropic.com\n"
                 "  This is separate from a Claude.ai subscription.")

    if not todo:
        print("\n  nothing to do")
        return

    # rough estimate: ~1,600 in + ~700 out per call
    rate_in = 1.0 if args.model == "haiku" else 2.0
    rate_out = 5.0 if args.model == "haiku" else 10.0
    est = len(todo) * (1600 * rate_in + 700 * rate_out) / 1e6
    print(f"  cost estimate: ~${est:.2f}\n")

    results = Counter()
    tin = tout = 0
    t0 = time.time()
    n = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(process, f, key, model): f for f in todo}
        for fut in as_completed(futs):
            cid, status, i_tok, o_tok = fut.result()
            with lock:
                n += 1
                tin += i_tok
                tout += o_tok
                results["ok" if status == "ok" else status.split(":")[0]] += 1
                if status.startswith("error"):
                    print(f"    {cid}: {status}")
                if n % 20 == 0 or n == len(todo):
                    rate = n / max(time.time() - t0, 1)
                    left = (len(todo) - n) / max(rate, 0.001) / 60
                    print(f"    {n}/{len(todo)}  ok={results['ok']}  "
                          f"~{left:.1f} min left")

    cost = (tin * rate_in + tout * rate_out) / 1e6

    rule("SUMMARY")
    for k, v in results.most_common():
        print(f"  {k:<20} {v:>6}")
    print(f"\n  tokens: {tin:,} in / {tout:,} out")
    print(f"  cost:   ${cost:.2f}")
    print(f"  time:   {(time.time()-t0)/60:.1f} min")
    print(f"  output: {MINED}")
    print(f"\n  mined total: {len(list(MINED.glob('*.json')))}/{len(files)}")
    print("\n  Next: aggregate.py to cluster these into prompt-ready patterns.")


if __name__ == "__main__":
    main()
