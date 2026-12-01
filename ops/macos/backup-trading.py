#!/usr/bin/env python3
"""Nightly snapshot of the trading folder: until 2026-12-01 ~/trading was the only copy of the run (ledger, broker
log, frozen test, saved bars). Run by com.daytrader.backup at 16:10 IST on weekdays (on wake if the Mac slept).

  - ~/trading-backups/trading-YYYY-MM-DD.tar.gz, the newest KEEP (14) kept
  - SQLite files (the ledger) are copied with SQLite's backup API, so a snapshot is consistent even mid-write;
    their -wal/-shm and *.lock files are left out
  - each archive is checked (it opens, the ledger copy passes integrity_check) before old ones are deleted
  - a failure is posted to the local alert relay (a macOS notification) and the exit code is 1
    python3 backup-trading.py            # snapshot now
    python3 backup-trading.py --list     # the snapshots kept
"""

import datetime
import glob
import os
import sqlite3
import sys
import tarfile
import tempfile
import urllib.request

SRC = os.path.expanduser("~/trading")
DEST = os.path.expanduser("~/trading-backups")
KEEP = 14
RELAY = "http://127.0.0.1:8737/"
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
SKIP_SUFFIX = (".lock", "-wal", "-shm", ".tmp")


def alert(text):
    try:
        req = urllib.request.Request(RELAY, data=text.encode("utf-8"), method="POST", headers={"Title": "backup"})
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:
        pass


def is_sqlite(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def snapshot(today):
    os.makedirs(DEST, exist_ok=True)
    out = os.path.join(DEST, "trading-%s.tar.gz" % today)
    tmp = out + ".part"
    dbs = 0
    with tempfile.TemporaryDirectory() as scratch, tarfile.open(tmp, "w:gz") as tar:
        for root, dirs, files in os.walk(SRC):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(root, name)
                arc = os.path.join("trading", os.path.relpath(path, SRC))
                if name.endswith(SKIP_SUFFIX) or name == ".DS_Store":
                    continue
                if is_sqlite(path):
                    copy = os.path.join(scratch, "%d.sqlite3" % dbs)
                    src, dst = sqlite3.connect(path), sqlite3.connect(copy)
                    with dst:
                        src.backup(dst)
                    src.close(), dst.close()
                    tar.add(copy, arcname=arc)
                    dbs += 1
                else:
                    tar.add(path, arcname=arc)
    os.replace(tmp, out)
    return out, dbs


def verify(path):
    with tarfile.open(path, "r:gz") as tar, tempfile.TemporaryDirectory() as scratch:
        names = tar.getnames()
        if not any(n.endswith("trader/config.json") for n in names):
            raise RuntimeError("no trader/config.json in %s" % path)
        for m in tar.getmembers():
            if m.name.endswith(".sqlite3"):
                tar.extract(m, scratch)
                db = sqlite3.connect(os.path.join(scratch, m.name))
                ok = db.execute("PRAGMA integrity_check").fetchone()[0]
                db.close()
                if ok != "ok":
                    raise RuntimeError("%s fails integrity_check: %s" % (m.name, ok))
        return len(names)


def rotate():
    kept = sorted(glob.glob(os.path.join(DEST, "trading-*.tar.gz")))
    for old in kept[:-KEEP]:
        os.remove(old)
    return kept[-KEEP:]


def main():
    if "--list" in sys.argv[1:]:
        for p in sorted(glob.glob(os.path.join(DEST, "trading-*.tar.gz"))):
            print("%s  %6.1f MB" % (p, os.path.getsize(p) / 1e6))
        return 0
    today = datetime.datetime.now(IST).date().isoformat()
    try:
        out, dbs = snapshot(today)
        n = verify(out)
        kept = rotate()
    except Exception as e:  # noqa: BLE001
        alert("Backup of ~/trading FAILED: %s" % e)
        print("backup failed: %r" % e, file=sys.stderr)
        return 1
    print("%s %s: %d files (%d SQLite), %.1f MB, %d snapshots kept"
          % (datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M"), out, n, dbs, os.path.getsize(out) / 1e6, len(kept)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
