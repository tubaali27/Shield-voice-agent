#!/usr/bin/env python3
"""
Recording downloader - diagnose then fix, in one run.

The bulk download failed on 128/128 calls and the error was swallowed by
a bad except clause, so we never saw the status code.

Most likely cause: the `recording` field is an API endpoint that redirects
to storage (S3/CDN). urllib follows the redirect but carries the CallRail
Authorization header to the new host, which rejects it.

This script tries five strategies on one real call, reports exactly what
each does, and then downloads a small batch using whichever worked.

Usage:
    python fix_recordings.py              # diagnose + test batch of 5
    python fix_recordings.py --batch 50   # bigger test batch
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CALLS = Path("data/raw/calls")
AUDIO = Path("data/raw/recordings")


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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url, headers, follow=True, timeout=60):
    """Returns (status, headers_dict, body_bytes). Never raises on HTTP errors."""
    opener = (urllib.request.build_opener() if follow
              else urllib.request.build_opener(NoRedirect))
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except urllib.error.URLError as e:
        return 0, {}, str(e.reason).encode()


def is_mp3(b):
    return (isinstance(b, (bytes, bytearray)) and len(b) > 5000
            and (b[:3] == b"ID3" or b[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
                 or b[:4] == b"RIFF"))


def report(label, status, headers, body):
    ct = headers.get("Content-Type", headers.get("content-type", "?"))
    loc = headers.get("Location", headers.get("location"))
    print(f"    {label:<34} {status:<5} {ct[:28]:<28} {len(body):>9} bytes")
    if loc:
        print(f"        Location: {loc[:120]}")
    if status >= 400 and body:
        print(f"        body: {body[:200].decode('utf-8','replace')}")
    return loc


# ---------------------------------------------------------------- strategies

def strat_direct_auth(url, auth):
    """What the broken code did."""
    s, h, b = fetch(url, {**auth, "Accept": "*/*"})
    return s, h, b


def strat_no_redirect(url, auth):
    s, h, b = fetch(url, {**auth, "Accept": "*/*"}, follow=False)
    return s, h, b


def strat_json_then_clean(url, auth):
    """Ask for JSON, extract the temp URL, fetch it WITHOUT auth."""
    s, h, b = fetch(url, {**auth, "Accept": "application/json"})
    if not (200 <= s < 300):
        return s, h, b, None
    try:
        parsed = json.loads(b.decode("utf-8"))
    except Exception:
        return s, h, b, None
    temp = next((parsed[k] for k in ("url", "recording", "mp3", "download_url")
                 if parsed.get(k)), None)
    return s, h, b, temp


def download(url, auth, method):
    """Download one recording using the strategy that worked. Returns bytes or None."""
    if method == "direct_auth":
        s, _, b = fetch(url, {**auth, "Accept": "*/*"})
        return b if is_mp3(b) else None

    if method == "redirect_clean":
        s, h, _ = fetch(url, {**auth, "Accept": "*/*"}, follow=False)
        loc = h.get("Location") or h.get("location")
        if not loc:
            return None
        s2, _, b2 = fetch(loc, {"Accept": "*/*"})
        return b2 if is_mp3(b2) else None

    if method == "json_clean":
        s, _, b, temp = strat_json_then_clean(url, auth)
        if not temp:
            return None
        s2, _, b2 = fetch(temp, {"Accept": "*/*"})
        return b2 if is_mp3(b2) else None

    if method == "json_auth":
        s, _, b, temp = strat_json_then_clean(url, auth)
        if not temp:
            return None
        s2, _, b2 = fetch(temp, {**auth, "Accept": "*/*"})
        return b2 if is_mp3(b2) else None

    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=int, default=5)
    args = ap.parse_args()

    load_env()
    key = os.environ.get("CALLRAIL_KEY")
    if not key:
        sys.exit("ERROR: CALLRAIL_KEY missing from .env")
    auth = {"Authorization": f'Token token="{key}"'}

    # gather calls that have a recording URL
    pool = []
    for f in sorted(CALLS.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("recording"):
            pool.append((d["id"], d["recording"]))
    if not pool:
        sys.exit(f"no calls with a recording URL in {CALLS}")

    cid, url = pool[0]
    rule("DIAGNOSTIC - ONE CALL, FIVE STRATEGIES")
    print(f"  call: {cid}")
    print(f"  url:  {url[:100]}\n")
    print(f"    {'strategy':<34} {'code':<5} {'content-type':<28} {'size':>9}")
    print(f"    {'-'*34} {'-'*5} {'-'*28} {'-'*9}")

    working = None

    # 1
    s, h, b = strat_direct_auth(url, auth)
    report("1 direct + auth (the old code)", s, h, b)
    if is_mp3(b):
        working = "direct_auth"

    # 2
    s2, h2, b2 = strat_no_redirect(url, auth)
    loc = report("2 no-follow + auth", s2, h2, b2)

    # 3 redirect target without auth
    if loc:
        s3, h3, b3 = fetch(loc, {"Accept": "*/*"})
        report("3 redirect target, NO auth", s3, h3, b3)
        if is_mp3(b3) and not working:
            working = "redirect_clean"

    # 4 json
    s4, h4, b4, temp = strat_json_then_clean(url, auth)
    report("4 accept:json", s4, h4, b4)
    if temp:
        print(f"        temp URL: {temp[:110]}")
        s5, h5, b5 = fetch(temp, {"Accept": "*/*"})
        report("5 temp URL, NO auth", s5, h5, b5)
        if is_mp3(b5) and not working:
            working = "json_clean"
        if not is_mp3(b5):
            s6, h6, b6 = fetch(temp, {**auth, "Accept": "*/*"})
            report("5b temp URL, WITH auth", s6, h6, b6)
            if is_mp3(b6) and not working:
                working = "json_auth"
    elif is_mp3(b4):
        print("        (json request returned MP3 bytes directly)")
        if not working:
            working = "direct_auth"

    rule("RESULT")
    if not working:
        print("  No strategy produced an MP3.")
        print("\n  Read the table above. Common causes:")
        print("    401/403  -> the read-only key lacks recording permission.")
        print("                Recordings are a separate scope in CallRail.")
        print("                Try the old write-enabled key to confirm.")
        print("    404      -> recording deleted or the URL shape changed")
        print("    200 but small -> an error page, not audio")
        print("\n  Paste this whole output back into the chat.")
        return

    print(f"  WORKING STRATEGY: {working}")

    # ---- test batch
    AUDIO.mkdir(parents=True, exist_ok=True)
    todo = [(c, u) for c, u in pool if not (AUDIO / f"{c}.mp3").exists()][:args.batch]

    rule(f"TEST BATCH - {len(todo)} RECORDINGS")
    ok = fail = 0
    total_bytes = 0
    t0 = time.time()

    for i, (c, u) in enumerate(todo, 1):
        b = download(u, auth, working)
        if b:
            (AUDIO / f"{c}.mp3").write_bytes(b)
            ok += 1
            total_bytes += len(b)
        else:
            fail += 1
            print(f"    failed: {c}")
        time.sleep(1.2)
        if i % 10 == 0:
            print(f"    {i}/{len(todo)}  ok={ok}")

    elapsed = time.time() - t0
    print(f"\n  saved {ok}, failed {fail}")

    if ok:
        avg_mb = total_bytes / ok / 1e6
        per_call = elapsed / len(todo)
        print(f"  average size: {avg_mb:.2f} MB")
        print(f"  seconds per call: {per_call:.1f}")
        rule("FULL ARCHIVE PROJECTION - 10,017 CALLS")
        print(f"  disk needed:  {avg_mb * 10017 / 1000:.1f} GB")
        print(f"  wall clock:   {per_call * 10017 / 3600:.1f} hours")
        print(f"  API requests: ~10,017  (daily cap is 10,000 -> 2 days)")
        print(f"\n  strategy to use: {working}")
        print("  Next: I will write the resumable bulk archiver using this strategy.")


if __name__ == "__main__":
    main()
