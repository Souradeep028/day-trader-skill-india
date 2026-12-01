#!/usr/bin/env python3
"""The ledger: every change to the broker log and the paper portfolio, kept in order. Standard library only.

trader/state/broker.json and trader/portfolio.json stay the files every tool reads. Each write to them is first
appended here (trader/state/ledger.sqlite3, SQLite in WAL mode, flushed to the disk) and only then written to
the file, so the files can always be rebuilt and checked:

  - an entry is the change (the records added, the fields that changed), or now and then the whole file; each
    carries the file's hash after it and a hash chain over every entry before it, so a damaged or edited
    ledger shows;
  - a fill changes both files: ticket.atomic() makes the pair one transaction. A process killed between the
    two (a power cut, a killed container) is rolled back the next time the broker log's lock is taken, so the
    portfolio never holds a fill the log does not (which a later sync would count twice);
  - when the lock is taken, a file that is missing or no longer reads is rebuilt from the ledger (the bad copy
    kept beside it), a write the process died in the middle of is finished, and a file changed by hand (or by
    an older copy of the pack) is kept as it is and logged as an outside edit.

    python3 ledger.py verify              # the hash chain, every file's replay and the files on disk
    python3 ledger.py log --last 20       # the latest changes, one line each
    python3 ledger.py show --file broker.json --at "2026-11-30 10:05"   # the file as it stood then

The first write by this version starts the ledger from the files as they are. To start over, move the whole
trader/state folder aside: a ledger without its files rebuilds them.
"""

import argparse
import contextlib
import datetime
import glob
import hashlib
import json
import os
import socket
import sqlite3
import sys

for _p in (os.path.dirname(os.path.abspath(__file__)),
           os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core")):
    if os.path.isfile(os.path.join(_p, "tradercore.py")) and _p not in sys.path:
        sys.path.append(_p)  # the shared clock and tables: core/tradercore.py (beside this file in a skill zip)
import tradercore  # noqa: E402

NAME = "ledger.sqlite3"
BROKEN = "ledger.broken"            # a write the ledger could not take: doctor fails until the next one logs it
FILES = ("broker.json", "portfolio.json")
ABSENT = "absent"                   # the hash of a file that does not exist
SNAPSHOT_MIN = 4096                 # changes since the last whole copy stay under the file's size (or this)
CHECK_EVERY_ENTRY = 200000          # verify hashes each entry's replay while the file is under this many bytes
STALE = 900                         # seconds: a transaction from another machine (a container) this old is dead

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    seq INTEGER PRIMARY KEY, at TEXT NOT NULL, file TEXT NOT NULL, form TEXT NOT NULL, why TEXT NOT NULL,
    writer TEXT NOT NULL, txn INTEGER, body TEXT NOT NULL, sha TEXT NOT NULL, chain TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS entries_file ON entries (file, seq);
CREATE TABLE IF NOT EXISTS txns (
    id INTEGER PRIMARY KEY, opened TEXT NOT NULL, writer TEXT NOT NULL, pid INTEGER NOT NULL,
    host TEXT NOT NULL, status TEXT NOT NULL, closed TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, file TEXT, kind TEXT NOT NULL, detail TEXT NOT NULL);
"""


class LedgerError(Exception):
    pass


def clock():
    """Now, IST, to the second (the ledger's own time: when it was written, not the trading clock)."""
    return tradercore.ist_now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- documents, hashes and changes

def canonical(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(doc):
    return ABSENT if doc is None else hashlib.sha256(canonical(doc).encode("utf-8")).hexdigest()


def diff(old, new):
    """The change from old to new: {"set": {key: value}, "del": [key], "list": {key: {"n": length, "was": the old
    length, "at": {index: item}}}}, so a record appended to a long list costs one record. None when either is not a JSON
    object (the whole document is kept then)."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    d = {}
    gone = sorted(set(old) - set(new))
    if gone:
        d["del"] = gone
    for k, v in new.items():
        o = old.get(k)
        if k in old and canonical(o) == canonical(v):
            continue
        if isinstance(v, list) and isinstance(o, list):
            at = {str(i): v[i] for i in range(len(v)) if i >= len(o) or canonical(o[i]) != canonical(v[i])}
            d.setdefault("list", {})[k] = {"n": len(v), "was": len(o), "at": at}
        else:
            d.setdefault("set", {})[k] = v
    return d


def patch(old, d):
    """old with the change d applied (a new object: old is not touched)."""
    new = dict(old)
    for k in d.get("del", []):
        new.pop(k, None)
    for k, v in d.get("set", {}).items():
        new[k] = v
    for k, ch in d.get("list", {}).items():
        base = old.get(k) if isinstance(old.get(k), list) else []
        lst = list(base[:ch["n"]]) + [None] * max(0, ch["n"] - len(base))
        for i, item in ch["at"].items():
            lst[int(i)] = item
        new[k] = lst
    return new


def chain_of(prev, seq, at, file, form, why, writer, txn, body, sha):
    blob = "\n".join([prev, str(seq), at, file, form, why, writer, "" if txn is None else str(txn), body, sha])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def summarize(form, why, body):
    """'+2 orders; paper_legs[3]; cash' for a change; 'whole file' for a full copy."""
    if form == "snapshot":
        return "whole file" if body != "null" else "no file"
    d = json.loads(body)
    parts = []
    for k, ch in sorted(d.get("list", {}).items()):
        was = ch.get("was", ch["n"])
        changed = sorted(int(i) for i in ch["at"] if int(i) < was)
        if ch["n"] > was:
            parts.append("+%d %s" % (ch["n"] - was, k))
        elif ch["n"] < was:
            parts.append("%s cut from %d to %d" % (k, was, ch["n"]))
        if changed:
            parts.append("%s[%s]" % (k, ",".join(str(i) for i in changed[:5]) + ("..." if len(changed) > 5 else "")))
    parts += sorted(d.get("set", {}))
    parts += ["-" + k for k in d.get("del", [])]
    return "; ".join(parts) or "no change"


# ---------------------------------------------------------------- files on disk

def write_file(path, doc):
    """The whole file, durably: a temporary file flushed to the disk, renamed over the old one, the folder
    flushed too, so a power cut leaves the old file or the new one, never half of one. None removes it."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if doc is None:
        if os.path.exists(path):
            os.remove(path)
        _fsync_dir(d or ".")
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(d or ".")


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return                                   # Windows cannot open a folder: the rename is all it gets
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def read_file(path):
    """("ok", doc) | ("missing", None) | ("corrupt", None)."""
    if not os.path.exists(path):
        return "missing", None
    try:
        with open(path, encoding="utf-8") as fh:
            return "ok", json.load(fh)
    except (OSError, ValueError):
        return "corrupt", None


# ---------------------------------------------------------------- the ledger

class Ledger(object):
    """One open ledger (trader/state/ledger.sqlite3). Files are named by their path from the ledger's folder
    ("broker.json", "../portfolio.json"). Use it with `with`: it closes its connection."""

    def __init__(self, folder):
        self.folder = os.path.abspath(folder)
        os.makedirs(self.folder, exist_ok=True)
        self.path = os.path.join(self.folder, NAME)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.after_commit = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.db.close()

    def name_of(self, path):
        return os.path.relpath(os.path.abspath(path), self.folder).replace(os.sep, "/")

    def path_of(self, name):
        return os.path.normpath(os.path.join(self.folder, name))

    @contextlib.contextmanager
    def tx(self):
        """One SQLite transaction; the file writes it queued (after_commit) run once it is on the disk."""
        self.db.execute("BEGIN IMMEDIATE")
        self.after_commit = []
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            self.after_commit = []
            raise
        self.db.execute("COMMIT")
        todo, self.after_commit = self.after_commit, []
        for fn in todo:
            fn()

    # ------------------------------------------------ reading

    def head(self, name):
        """(seq, sha) of the file's latest entry, or None."""
        return self.db.execute("SELECT seq, sha FROM entries WHERE file=? ORDER BY seq DESC LIMIT 1",
                               (name,)).fetchone()

    def files(self):
        return [r[0] for r in self.db.execute("SELECT DISTINCT file FROM entries ORDER BY file")]

    def doc_at(self, name, seq=None):
        """The file as it stood after entry seq (its latest when None); None when it did not exist then."""
        top = seq if seq is not None else (self.head(name) or (0,))[0]
        snap = self.db.execute("SELECT seq, body FROM entries WHERE file=? AND seq<=? AND form='snapshot' "
                               "ORDER BY seq DESC LIMIT 1", (name, top)).fetchone()
        if snap is None:
            return None
        doc = json.loads(snap[1])
        for form, body in self.db.execute("SELECT form, body FROM entries WHERE file=? AND seq>? AND seq<=? "
                                          "ORDER BY seq", (name, snap[0], top)):
            doc = json.loads(body) if form == "snapshot" else patch(doc, json.loads(body))
        return doc

    def seq_at(self, name, when):
        """The file's last entry at or before an IST time 'YYYY-MM-DD HH:MM[:SS]' (None before its first)."""
        r = self.db.execute("SELECT MAX(seq) FROM entries WHERE file=? AND at<=?", (name, when)).fetchone()
        return r[0]

    # ------------------------------------------------ writing

    def append(self, name, doc, why, writer, txn=None, base=None):
        """An entry (inside tx()): the change from the file's last state (base, when the caller has it) or,
        for a first entry, a large change or a file that is not an object, the whole file."""
        new_canon = "null" if doc is None else canonical(doc)
        sha = ABSENT if doc is None else hashlib.sha256(new_canon.encode("utf-8")).hexdigest()
        form, body = "snapshot", new_canon
        h = self.head(name)
        if h is not None and doc is not None:
            old = base if base is not None else self.doc_at(name)
            d = diff(old, json.loads(new_canon)) if old is not None else None
            if d is not None:
                dbody = canonical(d)
                last_snap = self.db.execute("SELECT MAX(seq) FROM entries WHERE file=? AND form='snapshot'",
                                            (name,)).fetchone()[0] or 0
                since = self.db.execute("SELECT COALESCE(SUM(LENGTH(body)), 0) FROM entries WHERE file=? AND "
                                        "seq>?", (name, last_snap)).fetchone()[0]
                if since + len(dbody) <= max(len(new_canon), SNAPSHOT_MIN):
                    form, body = "delta", dbody
        last = self.db.execute("SELECT seq, chain FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev = (last[0] + 1, last[1]) if last else (1, "")
        at = clock()
        self.db.execute("INSERT INTO entries (seq, at, file, form, why, writer, txn, body, sha, chain) VALUES "
                        "(?,?,?,?,?,?,?,?,?,?)", (seq, at, name, form, why, writer, txn, body, sha,
                                                  chain_of(prev, seq, at, name, form, why, writer, txn, body, sha)))
        return seq

    def event(self, kind, detail, name=None):
        self.db.execute("INSERT INTO events (at, file, kind, detail) VALUES (?,?,?,?)", (clock(), name, kind, detail))

    def write(self, path, doc, writer, txn=None):
        """Log the new file, then write it. A change the ledger had not seen (an outside edit, a write it
        missed) is logged first, so the history stays whole."""
        name = self.name_of(path)
        with self.tx():
            base = self._catch_up(path, name)
            seq = self.append(name, doc, "write", writer, txn, base=base)
            taken = self._clear_broken()
            self.after_commit.append(lambda: write_file(path, doc))
            for t in taken:
                self.after_commit.append(lambda t=t: _remove(t))
        return seq

    def _catch_up(self, path, name):
        """The file on disk as the base for the next change: logged first when the ledger has not seen it."""
        state, disk = read_file(path)
        h = self.head(name)
        if state != "ok":
            return None
        sha = digest(disk)
        if h is None:
            self.append(name, disk, "first use", "ledger")
            self.event("started", "the ledger starts from %s as it is" % name, name)
        elif sha != h[1]:
            self.append(name, disk, "outside edit", "ledger")
            self.event("outside edit", "%s was changed outside the pack (by hand, or an older copy of the code): "
                                       "kept as it is, and logged" % name, name)
        return disk

    def _clear_broken(self):
        """Notes of writes the ledger missed, logged as an event. Each note is first moved to a name of this
        process's own, so a note another process adds meanwhile is left for the next write. Returns the files
        to remove once the event is committed."""
        taken = []
        for p in sorted(glob.glob(os.path.join(self.folder, BROKEN + "*"))):
            mine = "%s.%d" % (os.path.join(self.folder, BROKEN), os.getpid())
            if p != mine:
                try:
                    os.replace(p, mine + ".%d" % len(taken))
                except OSError:
                    continue
                p = mine + ".%d" % len(taken)
            taken.append(p)
        texts = []
        for p in taken:
            try:
                with open(p, encoding="utf-8") as fh:
                    texts.append(fh.read().strip())
            except OSError:
                pass
        if taken:
            self.event("missed", "writes the ledger could not take, now logged as outside edits: %s"
                       % " ".join(texts)[-500:])
        return taken

    # ------------------------------------------------ transactions

    def begin(self, writer):
        with self.tx():
            cur = self.db.execute("INSERT INTO txns (opened, writer, pid, host, status) VALUES (?,?,?,?,?)",
                                  (clock(), writer, os.getpid(), HOST, "open"))
        return cur.lastrowid

    def end(self, txn, status="done"):
        with self.tx():
            self.db.execute("UPDATE txns SET status=?, closed=? WHERE id=?", (status, clock(), txn))

    # ------------------------------------------------ recovery, when the broker log's lock is taken

    def reconcile(self):
        """Roll back transactions a dead process left open, then bring each file on disk in line with the
        ledger. Returns what it did, one sentence each. Call it holding the broker log's lock."""
        notes, writes = [], {}
        with self.tx():
            for tid, writer, pid, host, opened in self.db.execute(       # the latest first: each is undone
                    "SELECT id, writer, pid, host, opened FROM txns WHERE status='open' ORDER BY id DESC").fetchall():
                if not dead(pid, host, opened):
                    continue
                notes += self._roll_back(tid, writer, opened, writes)
            for name in self.files():
                if name in writes:
                    continue
                note = self._line_up(name, writes)
                if note:
                    notes.append(note)
            for name, doc in writes.items():
                self.after_commit.append(lambda n=name, d=doc: write_file(self.path_of(n), d))
        return notes

    def _roll_back(self, tid, writer, opened, writes):
        rows = self.db.execute("SELECT file, MIN(seq), MAX(seq) FROM entries WHERE txn=? GROUP BY file",
                               (tid,)).fetchall()
        if not rows:
            self.db.execute("UPDATE txns SET status='empty', closed=? WHERE id=?", (clock(), tid))
            return []
        top = max(r[2] for r in rows)
        later = self.db.execute("SELECT COUNT(*) FROM entries WHERE seq>? AND (txn IS NULL OR txn<>?) AND why<>'rollback' "
                                "AND file IN (%s)" % ",".join("?" * len(rows)),
                                [top, tid] + [r[0] for r in rows]).fetchone()[0]
        if later:
            self.db.execute("UPDATE txns SET status='kept', closed=? WHERE id=?", (clock(), tid))
            text = ("%s (from %s) stopped part-way, but later writes built on it: kept as it is"
                    % (writer, opened))
            self.event("kept", text)
            return [text]
        for name, first, _ in rows:
            before = self.doc_at(name, first - 1)
            self.append(name, before, "rollback", "ledger", None)
            writes[name] = before
        self.db.execute("UPDATE txns SET status='rolled back', closed=? WHERE id=?", (clock(), tid))
        text = ("%s (from %s) stopped part-way through a fill: %s put back as they were before it, so the "
                "broker log and the portfolio agree; run it again" % (writer, opened, " and ".join(r[0] for r in rows)))
        self.event("rolled back", text)
        return [text]

    def _line_up(self, name, writes):
        path = self.path_of(name)
        state, disk = read_file(path)
        seq, sha = self.head(name)
        if (state == "ok" and digest(disk) == sha) or (state == "missing" and sha == ABSENT):
            return None
        if state in ("missing", "corrupt"):
            if state == "corrupt":
                aside = "%s.corrupt-%s" % (path, clock().replace(" ", "T").replace(":", ""))
                self.after_commit.insert(0, lambda: os.replace(path, aside))
            writes[name] = self.doc_at(name)
            text = "%s was %s: rebuilt from the ledger (entry %d)%s" % (
                name, "missing" if state == "missing" else "unreadable", seq,
                ", the bad copy kept beside it" if state == "corrupt" else "")
            self.event("restored", text, name)
            return text
        prev = self.db.execute("SELECT sha FROM entries WHERE file=? AND seq<? ORDER BY seq DESC LIMIT 1",
                               (name, seq)).fetchone()
        if prev and digest(disk) == prev[0]:
            writes[name] = self.doc_at(name)
            text = "%s: a write the process died in the middle of is finished from the ledger (entry %d)" % (name, seq)
            self.event("finished", text, name)
            return text
        n = self.append(name, disk, "outside edit", "ledger")
        text = ("%s was changed outside the pack (by hand, or an older copy of the code): kept as it is, logged as "
                "entry %d" % (name, n))
        self.event("outside edit", text, name)
        return text

    # ------------------------------------------------ checking

    def verify(self):
        """{"ok", "problems", "warnings", "entries", "files": {name: {"seq", "at"}}, "events": [...]}"""
        problems, warnings = [], []
        ic = self.db.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            problems.append("SQLite's integrity check: %s" % ic)
        prev, n, docs, last, size = "", 0, {}, {}, {}
        for row in self.db.execute("SELECT seq, at, file, form, why, writer, txn, body, sha, chain FROM entries "
                                   "ORDER BY seq"):
            seq, at, name, form, why, writer, txn, body, sha, chain = row
            n += 1
            if chain_of(prev, seq, at, name, form, why, writer, txn, body, sha) != chain:
                problems.append("entry %d does not match its hash: the ledger was changed or damaged from there on"
                                % seq)
                break
            prev = chain
            try:
                if form == "snapshot":
                    docs[name], size[name] = json.loads(body), len(body)
                elif docs.get(name) is None:
                    problems.append("entry %d changes %s before any whole copy of it" % (seq, name))
                    break
                else:
                    docs[name] = patch(docs[name], json.loads(body))
            except (ValueError, KeyError, TypeError, IndexError) as e:
                problems.append("entry %d does not read: %s" % (seq, e))
                break
            if (form == "snapshot" or size[name] < CHECK_EVERY_ENTRY) and digest(docs[name]) != sha:
                problems.append("entry %d: %s replays to a different file than was written" % (seq, name))
                break
            last[name] = {"seq": seq, "at": at, "sha": sha}
        for name, x in sorted(last.items()):
            if not problems and digest(docs[name]) != x["sha"]:
                problems.append("%s replays to a different file than its last entry says" % name)
            state, disk = read_file(self.path_of(name))
            if state == "corrupt":
                warnings.append("%s does not read: the next command that takes the broker log's lock rebuilds it"
                                % name)
            elif digest(disk) != x["sha"]:
                warnings.append("%s differs from the ledger's entry %d (changed outside the pack, or a write "
                                "stopped part-way): the next command that takes the broker log's lock settles it"
                                % (name, x["seq"]))
        open_ = sum(1 for pid, host, opened in self.db.execute(
            "SELECT pid, host, opened FROM txns WHERE status='open'") if dead(pid, host, opened))
        if open_:
            warnings.append("%d transaction%s a process died in the middle of: the next command that takes the "
                            "broker log's lock rolls %s back" % (open_, "" if open_ == 1 else "s",
                                                                 "it" if open_ == 1 else "them"))
        if glob.glob(os.path.join(self.folder, BROKEN + "*")):
            problems.append("a write did not reach the ledger (%s): the next write logs the file as it is"
                            % os.path.join(self.folder, BROKEN))
        events = [dict(zip(("at", "file", "kind", "detail"), r)) for r in self.db.execute(
            "SELECT at, file, kind, detail FROM events ORDER BY id DESC LIMIT 20")]
        return {"ok": not problems, "problems": problems, "warnings": warnings, "entries": n,
                "files": {k: {"seq": v["seq"], "at": v["at"]} for k, v in last.items()}, "events": events[::-1]}

    def history(self, name=None, last=20):
        q = "SELECT seq, at, file, form, why, writer, txn, body FROM entries"
        args = ()
        if name:
            q, args = q + " WHERE file=?", (name,)
        rows = self.db.execute(q + " ORDER BY seq DESC LIMIT ?", args + (last,)).fetchall()
        return [{"seq": r[0], "at": r[1], "file": r[2], "why": r[4], "writer": r[5], "txn": r[6],
                 "what": summarize(r[3], r[4], r[7])} for r in rows[::-1]]


HOST = socket.gethostname()


def dead(pid, host, opened, now=None):
    """Did the process that opened a transaction die? On this machine: its pid is gone (and it is not this
    process). From another machine or container (whose pids are not ours) or on Windows (where probing a pid is
    not safe): it is over STALE seconds old, longer than any writer holds the broker log's lock."""
    if host == HOST and os.name != "nt":
        if pid == os.getpid():
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False                     # alive, another user's
        return False
    try:
        age = (datetime.datetime.strptime(now or clock(), "%Y-%m-%d %H:%M:%S")
               - datetime.datetime.strptime(opened, "%Y-%m-%d %H:%M:%S")).total_seconds()
    except ValueError:
        return True
    return age > STALE


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def mark_broken(folder, error):
    """A write the ledger could not take: noted beside it (doctor fails on it) and logged by the next write."""
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, BROKEN), "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (clock(), error))
    except OSError:
        pass


def exists(folder):
    return os.path.exists(os.path.join(folder, NAME))


# ---------------------------------------------------------------- the command

def _find(lg, name):
    files = lg.files()
    if name in files:
        return name
    hits = [f for f in files if os.path.basename(f) == name]
    if len(hits) == 1:
        return hits[0]
    raise LedgerError("no file %r in the ledger (it has: %s)" % (name, ", ".join(files) or "nothing yet"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="The ledger of every change to the broker log and the portfolio.")
    ap.add_argument("--dir", default=os.path.join("trader", "state"), help="the ledger's folder (trader/state)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("verify", help="check the hash chain, each file's replay and the files on disk")
    p = sub.add_parser("log", help="the latest changes")
    p.add_argument("--file")
    p.add_argument("--last", type=int, default=20)
    p = sub.add_parser("show", help="a file as it stood at an entry or a time (printed: redirect it to keep it)")
    p.add_argument("--file", required=True, help="broker.json or portfolio.json")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--seq", type=int)
    g.add_argument("--at", help="IST, 'YYYY-MM-DD HH:MM'")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    if not exists(a.dir):
        print("No ledger in %s yet: the first write to the broker log or the portfolio starts it." % a.dir)
        return 0 if a.cmd != "show" else 1
    try:
        with Ledger(a.dir) as lg:
            if a.cmd == "verify":
                return _verify(lg)
            if a.cmd == "log":
                for h in lg.history(_find(lg, a.file) if a.file else None, a.last):
                    print("%5d  %s  %-17s %-14s %s%s" % (h["seq"], h["at"], h["file"], h["why"], h["what"],
                                                         "  (%s)" % h["writer"] if h["why"] == "write" else ""))
                return 0
            name = _find(lg, a.file)
            seq = a.seq if a.seq is not None else (lg.seq_at(name, a.at) if a.at else None)
            if a.at and seq is None:
                raise LedgerError("%s has no entry at or before %s" % (name, a.at))
            print(json.dumps(lg.doc_at(name, seq), indent=2))
            return 0
    except (LedgerError, sqlite3.Error) as e:
        print("ledger.py: %s" % e, file=sys.stderr)
        return 1


def _verify(lg):
    v = lg.verify()
    for name, x in sorted(v["files"].items()):
        print("%-18s entry %d, %s" % (name, x["seq"], x["at"]))
    for e in v["events"][-5:]:
        print("  %s  %s" % (e["at"], e["detail"]))
    for w in v["warnings"]:
        print("WARNING: " + w)
    for p_ in v["problems"]:
        print("PROBLEM: " + p_)
    print("%s: %d entries%s." % ("OK" if v["ok"] else "FAILED", v["entries"],
                                 ", the chain and every replay check out" if v["ok"] else ""))
    return 0 if v["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
