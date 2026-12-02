"""Kite Connect (v3) over HTTPS, standard library only: the calls the guardian makes and nothing else.

Kite(api_key, access_token) reads positions, orders and quotes and places, modifies and cancels orders with the
guardian's tag; every request is rate-limited to Kite's 10 a second and a refusal raises KiteError with Kite's own
message. The access token comes from kite_setup.py's daily login (trader/state/kite_session.json)."""

import hashlib
import json
import os
import sys
import time
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import orderticket  # noqa: E402
import reconcile  # noqa: E402


BASE = "https://api.kite.trade"


class KiteError(Exception):
    def __init__(self, message, kind=None, status=None):
        super().__init__(message)
        self.kind, self.status = kind, status


# ---------------------------------------------------------------- Kite Connect (v3), standard library only

REQUEST_GAP = 0.11                # seconds between Kite requests: under Kite Connect's 10 a second per API key
RATE_RETRIES = (1.0, 2.0)         # waits before trying again after Kite's 429 (too many requests: nothing was done)


class Kite:
    def __init__(self, api_key, access_token, base=BASE, timeout=7, gap=REQUEST_GAP, sleep=time.sleep,
                 clock=time.monotonic):
        self.api_key, self.token, self.base, self.timeout = api_key, access_token, base.rstrip("/"), timeout
        self.gap, self.sleep, self.clock, self.last = gap, sleep, clock, None

    def _pace(self):
        """Never two requests closer than REQUEST_GAP: a flat-by pass with three positions makes about 25 calls,
        and Kite refuses what goes over its rate limit, at the moment the exits matter most."""
        if self.last is not None:
            wait = self.gap - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.clock()

    def _req(self, method, path, data=None, auth=True):
        """One request, paced. A 429 (too many requests) is tried again after RATE_RETRIES: Kite did nothing with
        it, so even an order is safe to send again. Anything else, a timeout above all, is never retried here."""
        for wait in RATE_RETRIES + (None,):
            try:
                return self._send(method, path, data, auth)
            except KiteError as e:
                if e.status != 429 or wait is None:
                    raise
                self.sleep(wait)

    def _send(self, method, path, data=None, auth=True):
        self._pace()
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        headers = {"X-Kite-Version": "3", "User-Agent": "day-trader-guardian"}
        if auth:
            headers["Authorization"] = "token %s:%s" % (self.api_key, self.token)
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                doc = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                doc = json.loads(e.read().decode("utf-8"))
            except ValueError:
                doc = {}
            raise KiteError(doc.get("message") or str(e), doc.get("error_type"), e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise KiteError("no answer from Kite: %s" % e, "NetworkException")
        if doc.get("status") != "success":
            raise KiteError(doc.get("message") or "Kite said no", doc.get("error_type"))
        return doc.get("data")

    def positions(self):
        return {"data": self._req("GET", "/portfolio/positions")}

    def orders(self):
        return {"data": self._req("GET", "/orders")}

    def trades(self):
        return {"data": self._req("GET", "/trades")}

    def profile(self):
        return self._req("GET", "/user/profile")

    def place(self, params):
        return (self._req("POST", "/orders/regular", params) or {}).get("order_id")

    def modify(self, order_id, params):
        return self._req("PUT", "/orders/regular/%s" % urllib.parse.quote(order_id), params)

    def cancel(self, order_id):
        return self._req("DELETE", "/orders/regular/%s" % urllib.parse.quote(order_id))

    def instruments(self, exchange="NSE"):
        """Kite's instrument list for one exchange, as its CSV text (a few MB, once a day)."""
        headers = {"X-Kite-Version": "3", "User-Agent": "day-trader-guardian",
                   "Authorization": "token %s:%s" % (self.api_key, self.token)}
        req = urllib.request.Request("%s/instruments/%s" % (self.base, urllib.parse.quote(exchange)), headers=headers)
        self._pace()
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 30)) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise KiteError("Kite's instrument list: %s" % e, None, e.code)
        except (urllib.error.URLError, OSError) as e:
            raise KiteError("no answer from Kite: %s" % e, "NetworkException")

    def session(self, request_token, api_secret):
        checksum = hashlib.sha256((self.api_key + request_token + api_secret).encode()).hexdigest()
        return self._req("POST", "/session/token", {"api_key": self.api_key, "request_token": request_token,
                                                     "checksum": checksum}, auth=False)


def protection(cfg):
    """market_protection for MARKET and SL-M orders: the config's "guardian_market_protection", default -1 (Kite's
    automatic protection); null in the config leaves it out."""
    return cfg.get("guardian_market_protection", orderticket.MARKET_PROTECTION) if cfg is not None else \
        orderticket.MARKET_PROTECTION


def place_params(a, cfg):
    p = {"tradingsymbol": orderticket.tradingsymbol(a["symbol"]), "exchange": "NSE",
         "transaction_type": a["side"].upper(), "order_type": a["order_type"], "quantity": int(round(a["qty"])),
         "product": "MIS", "validity": "DAY", "tag": a["tag"][:20]}
    if a["order_type"] == "SL-M":
        p["trigger_price"] = "%.2f" % a["trigger"]
    mp = protection(cfg)
    if a["order_type"] in ("MARKET", "SL-M") and mp is not None:
        p["market_protection"] = mp
    return p


def send(kite, a, o, cfg):
    """One validated action to Kite. Returns a short result string."""
    if a["do"] == "place":
        return "order %s" % kite.place(place_params(a, cfg))
    if a["do"] == "cancel":
        kite.cancel(a["order_id"])
        return "cancelled"
    if a.get("order_type") == "MARKET":
        # a stop turned into a market close: the same shares, the same order, no gap without one
        params = {"order_type": "MARKET", "validity": "DAY", "quantity": int(round(o["pending"]))}
        mp = protection(cfg)
        if mp is not None:
            params["market_protection"] = mp
        kite.modify(a["order_id"], params)
        return "modified to MARKET"
    params = {"order_type": o["type"], "validity": "DAY"}
    params["quantity"] = int(round(a["qty"] if a.get("qty") is not None else o["pending"]))
    if o["type"] in reconcile.STOP_TYPES:
        params["trigger_price"] = "%.2f" % (a["trigger"] if a.get("trigger") is not None else o["trigger"])
    if o["type"] in ("LIMIT", "SL") and o.get("price"):
        params["price"] = "%.2f" % o["price"]
    kite.modify(a["order_id"], params)
    return "modified"
