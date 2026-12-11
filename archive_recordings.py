#!/usr/bin/env python3
"""
Recording archiver - Shield Funding voice agent project.

Archives all CallRail recordings to an SSH server before the 25-month
retention window deletes them. Oldest calls are from Jul 2024, so they
begin expiring around Sept 2026.

Streams: download to memory -> SFTP upload -> discard. Local disk never
holds more than one file (~1.6 MB), so a 16 GB archive runs fine on a
machine with 10 GB free.

Download strategy (verified working): the `recording` field returns JSON
containing a temporary URL. That URL must be fetched WITHOUT the CallRail
Authorization header - the storage host rejects it.

Two CallRail requests are NOT needed per call. Only one: the recording
endpoint. The storage download does not count against the rate limit.

Budget: ~10,000 requests against a 10,000/day cap -> expect 2 days.
The script stops cleanly when the daily cap nears and resumes on re-run.

.env additions required:
    SSH_HOST=1.2.3.4
    SSH_PORT=22
    SSH_USER=root
    SSH_PASSWORD=...            (or SSH_KEY_PATH=C:/Users/Home/.ssh/id_rsa)
    REMOTE_DIR=/opt/shield/recordings

Install once:
    pip install paramiko

Usage:
    python archive_recordings.py --test        # 5 files, verify the pipeline
    python archive_recordings.py               # full run, resumable
    python archive_recordings.py --local-only  # if running ON the server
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

INDEX_FIELDS = "recording,duration,start_time,direction,answered,landing_page_url"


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


# ------------------------------------------------------------------ callrail

class CallRail:
    def __init__(self, key, account):
        self.key, self.account = key, account
        self.h_used = self.d_used = 0
        self.h_max, self.d_max = 1000, 10000

    def _limits(self, headers):
        for k, v in headers.items():
            kl = k.lower()
            if kl == "x-rate-limit-hourly-used":
                self.h_used = int(v)
            elif kl == "x-rate-limit-hourly-allowed":
                self.h_max = int(v)
            elif kl == "x-rate-limit-daily-used":
                self.d_used = int(v)
            elif kl == "x-rate-limit-daily-allowed":
                self.d_max = int(v)

    def get(self, path, params=None):
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url, headers={"Authorization": f'Token token="{self.key}"',
                          "Accept": "application/json"})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    self._limits(r.headers)
                    body = json.loads(r.read().decode("utf-8"))
                    self._pace()
                    return body
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    w = int(e.headers.get("Retry-After", 60))
                    print(f"      429 - sleeping {w}s")
                    time.sleep(w)
                    continue
                raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:200]}")
            except urllib.error.URLError as e:
                time.sleep(4 * (attempt + 1))
        raise RuntimeError("5 retries exhausted")

    def _pace(self):
        frac = self.h_used / max(self.h_max, 1)
        time.sleep(10 if frac > 0.92 else 4 if frac > 0.75 else 1.1)

    def daily_exhausted(self, margin=60):
        return self.d_used >= self.d_max - margin


def fetch_bytes(url, timeout=120):
    """Fetch WITHOUT auth - storage rejects the CallRail header."""
    req = urllib.request.Request(url, headers={"Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def is_audio(b):
    return (isinstance(b, (bytes, bytearray)) and len(b) > 5000
            and (b[:3] == b"ID3" or b[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
                 or b[:4] == b"RIFF"))


# ----------------------------------------------------------------- uploaders

class LocalSink:
    """Used when the script runs ON the server."""
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, name, payload):
        (self.root / name).write_bytes(payload)

    def existing(self):
        return {p.name for p in self.root.glob("*.mp3")}

    def close(self):
        pass


class SFTPSink:
    """Streams bytes straight to the server. Nothing touches local disk."""
    def __init__(self, host, port, user, password, key_path, remote_dir):
        try:
            import paramiko
        except ImportError:
            sys.exit("ERROR: paramiko not installed.  pip install paramiko")

        self.paramiko = paramiko
        self.remote_dir = remote_dir.rstrip("/")

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = {"hostname": host, "port": int(port), "username": user, "timeout": 30}
        if key_path:
            kwargs["key_filename"] = key_path
        else:
            kwargs["password"] = password
        ssh.connect(**kwargs)

        self.ssh = ssh
        self.sftp = ssh.open_sftp()
        self._mkdirs(self.remote_dir)
        print(f"  connected: {user}@{host}:{port}  ->  {self.remote_dir}")

    def _mkdirs(self, path):
        parts, cur = path.strip("/").split("/"), ""
        for p in parts:
            cur += "/" + p
            try:
                self.sftp.stat(cur)
            except IOError:
                self.sftp.mkdir(cur)

    def put(self, name, payload):
        import io
        self.sftp.putfo(io.BytesIO(payload), f"{self.remote_dir}/{name}",
                        file_size=len(payload), confirm=True)

    def existing(self):
        try:
            return {n for n in self.sftp.listdir(self.remote_dir) if n.endswith(".mp3")}
        except IOError:
            return set()

    def close(self):
        try:
            self.sftp.close()
            self.ssh.close()
        except Exception:
            pass


# --------------------------------------------------------------------- index

def build_index(cr, company, months=25):
    if INDEX.exists():
        calls = json.loads(INDEX.read_text(encoding="utf-8"))
        print(f"  using cached index: {len(calls)} calls")
        return calls

    RAW.mkdir(parents=True, exist_ok=True)
    end = date.today()
    start = end - timedelta(days=int(months * 30.44))
    calls, page = [], 1
    print("  pulling index with the `recording` field (~41 requests)")

    while True:
        body = cr.get(f"/a/{cr.account}/calls.json", {
            "company_id": company, "per_page": 250, "page": page,
            "fields": INDEX_FIELDS,
            "start_date": start.isoformat(), "end_date": end.isoformat(),
        })
        batch = body.get("calls", [])
        calls.extend(batch)
        if page % 10 == 0 or len(batch) < 250:
            print(f"    page {page}: {len(calls)}/{body.get('total_records')}")
        if len(batch) < 250:
            break
        page += 1

    INDEX.write_text(json.dumps(calls, indent=2), encoding="utf-8")
    print(f"  saved index -> {INDEX}")
    return calls


def load_manifest():
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {}


def save_manifest(m):
    MANIFEST.write_text(json.dumps(m, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="5 files only")
    ap.add_argument("--limit", type=int, default=0, help="cap this run")
    ap.add_argument("--local-only", action="store_true",
                    help="write to REMOTE_DIR on this machine (running on the server)")
    args = ap.parse_args()

    load_env()
    cr = CallRail(need("CALLRAIL_KEY"), need("CALLRAIL_ACCOUNT"))
    company = need("CALLRAIL_COMPANY")

    rule("INDEX")
    calls = build_index(cr, company)
    with_audio = [c for c in calls if c.get("recording")]
    print(f"  calls with a recording: {len(with_audio)} / {len(calls)}")

    rule("DESTINATION")
    if args.local_only:
        sink = LocalSink(need("REMOTE_DIR"))
        print(f"  local sink: {os.environ['REMOTE_DIR']}")
    else:
        sink = SFTPSink(need("SSH_HOST"), os.environ.get("SSH_PORT", 22),
                        need("SSH_USER"), os.environ.get("SSH_PASSWORD"),
                        os.environ.get("SSH_KEY_PATH"), need("REMOTE_DIR"))

    manifest = load_manifest()
    already = sink.existing()
    print(f"  already on destination: {len(already)}")
    print(f"  manifest entries:       {len(manifest)}")

    todo = [c for c in with_audio
            if f"{c['id']}.mp3" not in already and c["id"] not in manifest]
    if args.test:
        todo = todo[:5]
    elif args.limit:
        todo = todo[:args.limit]

    rule(f"ARCHIVING {len(todo)} RECORDINGS")
    if not todo:
        print("  nothing to do - archive is complete")
        sink.close()
        return

    print(f"  daily budget used so far: {cr.d_used}/{cr.d_max}\n")

    ok = failed = 0
    total_bytes = 0
    t0 = time.time()

    try:
        for i, c in enumerate(todo, 1):
            cid = c["id"]

            if cr.daily_exhausted():
                print(f"\n  DAILY CAP REACHED ({cr.d_used}/{cr.d_max})")
                print("  Stopping cleanly. Re-run tomorrow - it resumes here.")
                break

            try:
                # 1. CallRail endpoint -> JSON containing a temporary URL
                req = urllib.request.Request(
                    c["recording"],
                    headers={"Authorization": f'Token token="{cr.key}"',
                             "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    cr._limits(r.headers)
                    doc = json.loads(r.read().decode("utf-8"))
                cr._pace()

                temp = next((doc[k] for k in ("url", "recording", "mp3", "download_url")
                             if doc.get(k)), None)
                if not temp:
                    raise RuntimeError("no temp url in response")

                # 2. storage host, NO auth header - does not count against the limit
                payload = fetch_bytes(temp)
                if not is_audio(payload):
                    raise RuntimeError(f"not audio ({len(payload)} bytes)")

                # 3. straight to the server
                sink.put(f"{cid}.mp3", payload)

                manifest[cid] = {
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest()[:16],
                    "started_at": c.get("start_time"),
                    "duration_s": c.get("duration"),
                }
                ok += 1
                total_bytes += len(payload)

            except Exception as e:
                failed += 1
                manifest[cid] = {"error": str(e)[:120]}
                print(f"    FAIL {cid}: {str(e)[:90]}")

            if i % 50 == 0:
                save_manifest(manifest)
                rate = i / max(time.time() - t0, 1)
                left = (len(todo) - i) / max(rate, 0.01) / 3600
                print(f"    {i}/{len(todo)}  ok={ok} fail={failed}  "
                      f"{total_bytes/1e9:.2f} GB  daily={cr.d_used}/{cr.d_max}  "
                      f"~{left:.1f}h left")

    except KeyboardInterrupt:
        print("\n  interrupted - progress saved, re-run to resume")

    save_manifest(manifest)
    sink.close()

    rule("RUN SUMMARY")
    elapsed = time.time() - t0
    print(f"  uploaded:  {ok}")
    print(f"  failed:    {failed}")
    print(f"  bytes:     {total_bytes/1e9:.2f} GB")
    print(f"  elapsed:   {elapsed/60:.1f} min")
    done = sum(1 for v in manifest.values() if "bytes" in v)
    print(f"\n  archive progress: {done}/{len(with_audio)} "
          f"({done/max(len(with_audio),1)*100:.1f}%)")
    print(f"  manifest: {MANIFEST}")
    if done < len(with_audio):
        print("\n  Re-run to continue. Safe to interrupt at any time.")


if __name__ == "__main__":
    main()
