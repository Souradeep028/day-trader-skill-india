"""trader-broker's kitews.py and the guardian's wake-up on Kite's pushed order updates, against a WebSocket server
on this machine that talks the way Kite's does: a ping, Kite's one-byte binary heartbeat, an order update split
into two fragments, then a close."""

import base64
import hashlib
import json
import socket
import struct
import threading
import time
import unittest

from _load import load

g = load("trader-broker", "guardian")
ws = g.kitews

ORDER = {"type": "order", "data": {"order_id": "151220000000000", "status": "COMPLETE", "tradingsymbol": "INFY",
                                   "transaction_type": "BUY", "filled_quantity": 41, "tag": "dtsabcdef01"}}


def frame(op, payload, fin=True):
    """A server's frame: never masked."""
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | op])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


def read_frame(conn):
    """A client's frame, unmasked: (opcode, payload). A client must mask every frame."""
    b0, b1 = conn.recv(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", conn.recv(2))[0]
    assert b1 & 0x80, "a client frame must be masked"
    mask = conn.recv(4)
    data = b""
    while len(data) < n:
        data += conn.recv(n - len(data))
    return b0 & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class FakeKiteWS:
    """Serves `script` (a list of frames to send) on each connection, then closes; records what it saw."""

    def __init__(self, scripts):
        self.scripts, self.paths, self.pongs = list(scripts), [], []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while self.scripts:
            conn, _ = self.srv.accept()
            script = self.scripts.pop(0)
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(1024)
            lines = req.decode().split("\r\n")
            self.paths.append(lines[0].split()[1])
            key = [x.split(":", 1)[1].strip() for x in lines if x.lower().startswith("sec-websocket-key")][0]
            accept = base64.b64encode(hashlib.sha1((key + ws.GUID).encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            for item in script:
                if item == "await-pong":
                    op, data = read_frame(conn)
                    self.pongs.append((op, data))
                else:
                    conn.sendall(item)
            time.sleep(0.05)
            conn.close()
        self.srv.close()

    def url(self):
        return "ws://127.0.0.1:%d/" % self.port


def kite_script():
    text = json.dumps(ORDER).encode()
    return [frame(ws.PING, b"hi"), "await-pong", frame(ws.BINARY, b"\x00"),
            frame(ws.TEXT, text[:20], fin=False), frame(0, text[20:]),
            frame(ws.TEXT, json.dumps({"type": "message", "data": "hello"}).encode()), frame(ws.CLOSE, b"")]


class OrderUpdates(unittest.TestCase):
    def test_an_order_update_arrives_whole_and_the_ping_is_answered(self):
        srv = FakeKiteWS([kite_script()])
        got, said, stop = [], [], threading.Event()

        def on_order(data):
            got.append(data)
            stop.set()
        ws.order_updates(ws.kite_url("key", "tok", srv.url()), on_order, stop, say=said.append)
        self.assertEqual(got, [ORDER["data"]])
        self.assertEqual(srv.pongs, [(ws.PONG, b"hi")])
        self.assertEqual(srv.paths, ["/?api_key=key&access_token=tok"])
        self.assertEqual(said, ["order updates: connected to Kite"])

    def test_it_reconnects_after_a_drop(self):
        srv = FakeKiteWS([[frame(ws.CLOSE, struct.pack("!H", 1001) + b"going away")], kite_script()])
        got, said, stop = [], [], threading.Event()
        real = ws.BACKOFF
        ws.BACKOFF = (0.01,)
        try:
            ws.order_updates(srv.url(), lambda d: (got.append(d), stop.set()), stop, say=said.append)
        finally:
            ws.BACKOFF = real
        self.assertEqual(got, [ORDER["data"]])
        self.assertEqual(said, ["order updates: connected to Kite",
                                "order updates: Kite closed the connection: going away; polling every pass until "
                                "it is back",
                                "order updates: connected to Kite again"])

    def test_a_server_that_does_not_upgrade(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def answer():
            c, _ = srv.accept()
            c.recv(1024)
            c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            c.close()
        threading.Thread(target=answer, daemon=True).start()
        try:
            with self.assertRaises(ws.WSError) as e:
                ws.connect("ws://127.0.0.1:%d/" % srv.getsockname()[1])
        finally:
            srv.close()
        self.assertIn("403", str(e.exception))


class GuardianWakes(unittest.TestCase):
    def test_a_pushed_update_wakes_the_next_pass_early(self):
        srv = FakeKiteWS([kite_script()])

        class K:
            api_key, token = "key", "tok"
        wake, real = threading.Event(), ws.URL
        real_env = g.kitews.kite_url
        g.kitews.kite_url = lambda k, t, base=None: real_env(k, t, srv.url())
        try:
            stop = g.start_order_updates({}, K(), wake, say=lambda s: None)
            slept = []
            t0 = time.monotonic()
            self.assertTrue(g.wait_for_pass(10, wake, sleep=slept.append))
            self.assertLess(time.monotonic() - t0, 5)                     # woke on the update, not after 10 s
            self.assertEqual(slept, [g.SETTLE])
            stop.set()
        finally:
            g.kitews.kite_url = real_env
        self.assertFalse(g.wait_for_pass(0.01, wake))                     # nothing pushed: the full wait

    def test_off_in_the_config_or_without_a_session(self):
        class K:
            api_key, token = "key", "tok"
        self.assertIsNone(g.start_order_updates({"guardian_order_updates": False}, K(), threading.Event()))
        self.assertIsNone(g.start_order_updates({}, object(), threading.Event()))


if __name__ == "__main__":
    unittest.main()
