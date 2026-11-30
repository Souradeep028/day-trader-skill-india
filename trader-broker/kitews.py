"""Kite's order updates, pushed over its WebSocket (wss://ws.kite.trade), for the live guardian. Standard library
only, Python 3.8 and later.

Why. The guardian reads Kite's positions and orders every 5 seconds. A live entry that fills just after a pass is
then up to 5 seconds without its stop at the broker, the riskiest moment of a live trade. Kite pushes every order
change (a fill, a partial fill, a rejection, a cancel) to a WebSocket the moment it happens, so the guardian
listens there and runs a pass at once; the 5-second reads stay as they were, so a dropped connection only takes
the guardian back to polling. The pushed update only wakes the guardian: what it does is still decided from a
fresh read of Kite's book, never from the message.

The client is a minimal RFC 6455 one: the HTTP upgrade, masked frames out, pings answered, fragments joined, and
binary frames (Kite's market ticks and its one-byte heartbeat) skipped. It reconnects after 1, 2, 5, 10, then 30
seconds. It never sends anything to Kite but the handshake, pongs and a close: no subscription, no order.
"""

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import urllib.parse

URL = "wss://ws.kite.trade"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BACKOFF = (1, 2, 5, 10, 30)     # seconds before each reconnection
QUIET = 30                      # seconds with nothing from Kite (it sends a heartbeat every second): a dead link
TEXT, BINARY, CLOSE, PING, PONG = 1, 2, 8, 9, 10


class WSError(Exception):
    pass


def kite_url(api_key, access_token, base=None):
    base = base or os.environ.get("KITE_WS_URL") or URL
    return base + ("&" if "?" in base else "?") + urllib.parse.urlencode({"api_key": api_key,
                                                                         "access_token": access_token})


class Conn(object):
    def __init__(self, sock, buf=b""):
        self.sock, self.buf = sock, buf

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise WSError("the connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, opcode, payload=b""):
        """One frame, masked (a client's frames must be)."""
        mask, n = os.urandom(4), len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self):
        """The next whole message as (opcode, bytes): pings answered, pongs skipped, fragments joined."""
        parts, first = [], None
        while True:
            b0, b1 = self._read(2)
            fin, op, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == PING:
                self.send(PONG, data)
                continue
            if op == PONG:
                continue
            if op == CLOSE:
                raise WSError("Kite closed the connection%s" % (": " + data[2:].decode("utf-8", "replace")
                                                                 if len(data) > 2 else ""))
            if op:
                first = op
            parts.append(data)
            if fin:
                return first, b"".join(parts)

    def close(self):
        try:
            self.send(CLOSE, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect(url, timeout=10):
    """The WebSocket handshake; returns a Conn. wss:// over TLS, ws:// in the clear (the tests)."""
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname, u.port or (443 if u.scheme == "wss" else 80)
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if u.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nX-Kite-Version: 3\r\n"
                      "User-Agent: day-trader-guardian\r\n\r\n" % (path, host, key)).encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(1024)
            if not chunk:
                raise WSError("the connection closed during the handshake")
            head += chunk
            if len(head) > 16384:
                raise WSError("an answer to the handshake that never ends")
        head, rest = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if len(lines[0].split()) < 2 or lines[0].split()[1] != "101":
            raise WSError("Kite did not open the WebSocket: %s" % lines[0][:80])
        headers = dict((k.strip().lower(), v.strip()) for k, v in (x.split(":", 1) for x in lines[1:] if ":" in x))
        want = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != want:
            raise WSError("the handshake's Sec-WebSocket-Accept is wrong")
        sock.settimeout(QUIET)
        return Conn(sock, rest)
    except BaseException:
        sock.close()
        raise


def order_updates(url, on_order, stop, say=print, connect_=connect):
    """Until stop (a threading.Event) is set: connect, call on_order(data) for each of Kite's order updates
    ({"type": "order", "data": {...}}), and reconnect after a pause when the link drops. Says when it connects,
    and when it is lost (once until it is back)."""
    tries, down = 0, None
    while not stop.is_set():
        conn = None
        try:
            conn = connect_(url)
            tries = 0
            say("order updates: connected to Kite%s" % (" again" if down else ""))
            down = None
            while not stop.is_set():
                op, data = conn.recv()
                if op != TEXT:
                    continue                    # market ticks and Kite's heartbeat
                try:
                    msg = json.loads(data.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "order":
                    on_order(msg.get("data") or {})
                elif isinstance(msg, dict) and msg.get("type") == "error":
                    say("order updates: Kite says %s" % msg.get("data"))
        except (WSError, OSError) as e:          # socket.timeout and ssl.SSLError are OSErrors
            if down is None:
                down = str(e)
                say("order updates: %s; polling every pass until it is back" % e)
        finally:
            if conn is not None:
                conn.close()
        stop.wait(BACKOFF[min(tries, len(BACKOFF) - 1)])
        tries += 1
