#!/usr/bin/env python3
"""
Recording archiver v2 - Shield Funding voice agent project.

v1 archived 2,557 recordings then failed 6,813 with HTTP 429. Three bugs:

  1. PACING TOO FAST. v1 slept 1.1s between requests (~3,270/hour) against
     a 1,000/hour limit. It burned the hourly budget in ~20 minutes, then
     429'd for the remaining 40 minutes of every hour.

  2. NO 429 RETRY ON THE RECORDING FETCH. That call bypassed the client's
     retry logic and used urlopen directly, so a 429 raised straight into
     the generic handler.

  3. FAILURES WERE WRITTEN TO THE MANIFEST as if permanent, so a re-run
     would skip all 6,813 forever.

v2 enforces a hard 3.7s floor (1,000/hour = 3.6s), routes every CallRail
call through one retrying method, and keeps failures out of the manifest
so they are retried automatically.

On first run it purges the false failures v1 recorded.

Expect ~6.8 hours for the remaining calls. That is the rate limit, not
the network - there is no way to go faster.

Usage:
    python3 archive_v2.py --clean     # purge v1's false failures, show status
    python3 archive_v2.py             # resume archiving
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

BASE = "https://api.callrail.com/v3"
RAW = Path("data/raw")
INDEX = RAW / "index_recordings.json"
MANIFEST = RAW / "archive_manifest.json"

# 1,000 requests/hour = one every 3.6s. 3.75 gives a little headroom.
MIN_INTERVAL = 3.75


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


def need(name):
    v = os.environ.get(name)
    if not v:
        sys.exit(f"ERROR: {name} not set in .env")
    return v


class CallRail:
    """Every CallRail request goes through here. Nothing bypasses the pacing."""

    def __init__(self, key, account):
        self.key, self.account = key, account
        self.h_used = self.d_used = 0
        self.h_max, self.d_max = 1000, 10000
        self.last_call = 0.0
        self.throttle_waits = 0

    def _read_limits(self, headers):
        for k, v in headers.items():
            kl = k.lower()
            try:
                if kl == "x-rate-limit-hourly-used":
                    self.h_used = int(v)
                elif kl == "x-rate-limit-hourly-allowed":
                    self.h_max = int(v)
                elif kl == "x-rate-limit-daily-used":
                    self.d_used = int(v)
                elif kl == "x-rate-limit-daily-allowed":
                    self.d_max = int(v)
            except ValueError:
                pass

    def _wait_turn(self):
        """Hard floor between requests. This is what v1 was missing."""
        gap = time.time() - self.last_call
        if gap < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - gap)
        self.last_call = time.time()

    def request(self, url, accept="application/json"):
        """Returns parsed JSON. Retries 429 by honouring Retry-After."""
        for attempt in range(6):
            self._wait_turn()
            req = urllib.request.Request(
                url, headers={"Authorization": f'Token token="{self.key}"',
                              "Accept": accept})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    self._read_limits(r.headers)
                    return json.loads(r.read().decode("utf-8"))

            except urllib.error.HTTPError as e:
                self._read_limits(e.headers)
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", 0) or 0)
                    if not wait:
                        # no header: wait out the rest of the hour
                        wait = 300
                    self.throttle_waits += 1
                    print(f"      429 - hourly budget spent "
                          f"({self.h_used}/{self.h_max}), sleeping {wait}s")
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"HTTP {e.code}: "
                                   f"{e.read().decode('utf-8','replace')[:160]}")

            except urllib.error.URLError as e:
                time.sleep(4 * (attempt + 1))

        raise RuntimeError("429 retries exhausted")

    def get(self, path, params=None):
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self.request(url)

    def daily_exhausted(self, margin=40):
        return self.d_used >= self.d_max - margin


def fetch_audio(url, timeout=120):
    """Storage host. No auth header, and does NOT count against the rate limit."""
    req = urllib.request.Request(url, headers={"Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def is_audio(b):
    return (isinstance(b, (bytes, bytearray)) and len(b) > 5000
            and (b[:3] == b"ID3" or b[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
                 or b[:4] == b"RIFF"))


def build_index(cr, company, months=25):
    if INDEX.exists():
        calls = json.loads(INDEX.read_text(encoding="utf-8"))
        print(f"  cached index: {len(calls)} calls")
        return calls

    RAW.mkdir(parents=True, exist_ok=True)
    end = date.today()
    start = end - timedelta(days=int(months * 30.44))
    calls, page = [], 1
    while True:
        body = cr.get(f"/a/{cr.account}/calls.json", {
            "company_id": company, "per_page": 250, "page": page,
            "fields": "recording,duration,start_time,direction,answered,landing_page_url",
            "start_date": start.isoformat(), "end_date": end.isoformat()})
        batch = body.get("calls", [])
        calls.extend(batch)
        if len(batch) < 250:
            break
        page += 1
    INDEX.write_text(json.dumps(calls, indent=2), encoding="utf-8")
    return calls


def clean_manifest():
    """Remove v1's false failures so they get retried."""
    if not MANIFEST.exists():
        print("  no manifest yet")
        return {}
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    good = {k: v for k, v in m.items() if "bytes" in v}
    bad = len(m) - len(good)
    if bad:
        MANIFEST.write_text(json.dumps(good, indent=2), encoding="utf-8")
        print(f"  purged {bad} failure entries - those calls will be retried")
    else:
        print("  manifest clean")
    print(f"  successful entries kept: {len(good)}")
    return good


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", action="store_true", help="purge failures then exit")
    ap.add_argument("--dest", default="/opt/shield/recordings")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    load_env()

    rule("MANIFEST CLEANUP")
    manifest = clean_manifest()
    if args.clean:
        return

    cr = CallRail(need("CALLRAIL_KEY"), need("CALLRAIL_ACCOUNT"))
    company = need("CALLRAIL_COMPANY")
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)

    rule("INDEX")
    calls = build_index(cr, company)
    with_audio = [c for c in calls if c.get("recording")]
    on_disk = {p.stem for p in dest.glob("*.mp3")}
    print(f"  calls with a recording: {len(with_audio)}")
    print(f"  already on disk:        {len(on_disk)}")

    todo = [c for c in with_audio if c["id"] not in on_disk]
    if args.limit:
        todo = todo[:args.limit]

    rule(f"ARCHIVING {len(todo)} RECORDINGS")
    hours = len(todo) * MIN_INTERVAL / 3600
    print(f"  pacing:   one request every {MIN_INTERVAL}s (1,000/hour limit)")
    print(f"  estimate: ~{hours:.1f} hours - this is the rate limit, not the network")
    print(f"  daily budget: {cr.d_used}/{cr.d_max}\n")

    ok = failed = 0
    total_bytes = 0
    t0 = time.time()

    try:
        for i, c in enumerate(todo, 1):
            cid = c["id"]

            if cr.daily_exhausted():
                print(f"\n  DAILY CAP REACHED ({cr.d_used}/{cr.d_max})")
                print("  Stopping cleanly. Re-run tomorrow to continue.")
                break

            try:
                doc = cr.request(c["recording"])
                temp = next((doc[k] for k in ("url", "recording", "mp3", "download_url")
                             if doc.get(k)), None)
                if not temp:
                    raise RuntimeError("no temp url in response")

                payload = fetch_audio(temp)
                if not is_audio(payload):
                    raise RuntimeError(f"not audio ({len(payload)} bytes)")

                (dest / f"{cid}.mp3").write_bytes(payload)
                manifest[cid] = {
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest()[:16],
                    "started_at": c.get("start_time"),
                    "duration_s": c.get("duration"),
                }
                ok += 1
                total_bytes += len(payload)

            except Exception as e:
                # deliberately NOT written to the manifest - retried next run
                failed += 1
                print(f"    FAIL {cid}: {str(e)[:80]}")

            if i % 25 == 0:
                MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                elapsed = time.time() - t0
                left = (len(todo) - i) * MIN_INTERVAL / 3600
                print(f"    {i}/{len(todo)}  ok={ok} fail={failed}  "
                      f"{total_bytes/1e9:.2f} GB  "
                      f"h={cr.h_used}/{cr.h_max} d={cr.d_used}/{cr.d_max}  "
                      f"~{left:.1f}h left")

    except KeyboardInterrupt:
        print("\n  interrupted - progress saved")

    MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    rule("RUN SUMMARY")
    print(f"  uploaded this run: {ok}")
    print(f"  failed this run:   {failed}  (will be retried on the next run)")
    print(f"  bytes:             {total_bytes/1e9:.2f} GB")
    print(f"  elapsed:           {(time.time()-t0)/60:.1f} min")
    print(f"  throttle waits:    {cr.throttle_waits}")

    done = len(list(dest.glob("*.mp3")))
    print(f"\n  archive: {done}/{len(with_audio)} ({done/max(len(with_audio),1)*100:.1f}%)")
    if done < len(with_audio):
        print("  Re-run to continue.")


if __name__ == "__main__":
    main()
