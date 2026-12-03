#!/usr/bin/env python3
"""Local alert relay: the pack's NOTIFY_URL (http://127.0.0.1:8737/). Every alert the scheduler, the session guard
(and a live guardian) sends is POSTed here, shown as a macOS notification, appended to trader/logs/alerts.log, and
pushed to your phone through ntfy.sh on the private topic in ~/trading/launchd/.ntfy-topic (subscribe to it in the
ntfy app). ntfy.sh sees the alert lines only: no trades, no keys. A push that fails (no network just after a wake)
is queued in trader/state/ntfy-pending.jsonl and sent with the next alert, or by GET /flush. Listens on 127.0.0.1
only. GET / answers "ok" (the session guard checks it). Run by the LaunchAgent com.daytrader.notify, always on.
Without the topic file it only shows and logs, as before (2026-12-01: Mac-only alerts never reached anyone with the
lid closed)."""

import datetime
import http.server
import json
import os
import socket
import subprocess
import threading
import urllib.request

PORT = 8737
TRADING = os.path.expanduser("~/trading")
LOG = os.path.join(TRADING, "trader", "logs", "alerts.log")
TOPIC_FILE = os.path.join(TRADING, "launchd", ".ntfy-topic")
PENDING = os.path.join(TRADING, "trader", "state", "ntfy-pending.jsonl")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_LOCK = threading.Lock()

# IPv4 before IPv6 when reaching ntfy.sh, as core/tradercore.py does for the run (2026-12-03: the Wi-Fi gave out
# IPv6 addresses with no IPv6 route, and every push first waited out its timeout).
_GETADDRINFO = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_GETADDRINFO(*a, **k), key=lambda info: info[0] != socket.AF_INET)


def now():
    return datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def log(line):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (now(), line))


def topic():
    try:
        with open(TOPIC_FILE, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def push(text, title, at):
    """One alert to ntfy.sh. True when it was taken (or phone alerts are off)."""
    t = topic()
    if not t:
        return True
    body = text if at is None else "%s (sent late; raised %s IST)" % (text, at)
    req = urllib.request.Request("https://ntfy.sh/" + t, data=body.encode("utf-8")[:4000], method="POST",
                                 headers={"Title": title.encode("ascii", "replace").decode("ascii")})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001  (an alert that cannot leave now is queued, never lost)
        return False


def flush():
    """Send what is queued, oldest first; keep what still fails. Returns how many went."""
    if not os.path.exists(PENDING):
        return 0
    with open(PENDING, encoding="utf-8") as fh:
        items = [json.loads(l) for l in fh if l.strip()]
    left = [i for i in items if not push(i["text"], i["title"], i["at"])]
    with open(PENDING + ".tmp", "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(i) + "\n" for i in left)
    os.replace(PENDING + ".tmp", PENDING)
    return len(items) - len(left)


def show(text, title="day-trader"):
    log("[%s] %s" % (title, text))
    # the text goes in as an argument, never into the script, so no quoting can break it
    subprocess.call(["/usr/bin/osascript", "-e", "on run argv", "-e",
                     'display notification (item 1 of argv) with title (item 2 of argv) sound name "Basso"',
                     "-e", "end run", text[:1000], title[:100]])
    with _LOCK:
        sent = flush()
        if sent:
            log("[ntfy] %d queued alert(s) sent" % sent)
        if not push(text, title, None):
            os.makedirs(os.path.dirname(PENDING), exist_ok=True)
            with open(PENDING, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"text": text, "title": title, "at": now()}) + "\n")
            log("[ntfy] push failed: queued")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = min(int(self.headers.get("Content-Length") or 0), 4000)
        text = self.rfile.read(n).decode("utf-8", "replace").strip() or "(empty alert)"
        title = self.headers.get("Title") or "day-trader"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok\n")
        threading.Thread(target=show, args=(text, title), daemon=True).start()   # the sender never waits on ntfy

    def do_GET(self):
        if self.path.startswith("/flush"):
            with _LOCK:
                sent = flush()
            body = ("flushed %d\n" % sent).encode()
        else:
            body = b"ok\n"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
