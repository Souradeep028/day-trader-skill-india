#!/usr/bin/env python3
"""Connect a trading folder to your Zerodha Kite account, in one command, read-only. Standard library only.

    mkdir -p ~/trading && cd ~/trading
    python3 ~/day-trader/trader-broker/kite_setup.py                    # set up, log in, check
    python3 ~/day-trader/trader-broker/kite_setup.py --save kite-sample.json   # also keep Kite's answers, redacted
    python3 ~/day-trader/trader-broker/kite_setup.py --remember         # keep the key and secret in .env (yours only)

It does, in order:
  1. the folder   NSE's lists and a PAPER config (trader/config.json), as `trader.py setup` does. A config that is
                  already there is left exactly as it is.
  2. your app     the Kite Connect app's API key and secret (developers.kite.trade): KITE_API_KEY and KITE_API_SECRET
                  from the environment, else from the trading folder's .env, else typed here (the secret is not
                  shown). The secret is written down only with --remember, which (after a login that worked) keeps
                  both in .env, readable by you only; a .env others can read is refused. Without it, never.
  3. the login    opens Kite's login page; after you log in, Kite sends the browser to your app's redirect URL. Paste
                  that whole address (or just its request_token) here. Today's session goes to
                  trader/state/kite_session.json, readable by you only, and expires tomorrow morning. Skipped when
                  today's session is already there (--relogin to log in again).
  4. the check    Kite's profile, positions, orders and trades, read only: whether NSE, intraday (MIS) and SL-M
                  orders are open to this account, and what is held and pending now. --save FILE keeps Kite's
                  answers with your name, user id, e-mail and other personal fields taken out, for the pack's tests.
Nothing here places, changes or cancels an order. The config stays on paper; going live is your own edit.
Not financial advice.
"""

import argparse
import getpass
import os
import re
import sys
import urllib.parse
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [p for p in (HERE, os.path.join(os.path.dirname(HERE), "core")) if p not in sys.path]
import tradercore  # noqa: E402,F401  (unused here: the canonical preamble, as in every tool)
import guardian  # noqa: E402
import kitebook  # noqa: E402
import scheduler  # noqa: E402
import reconcile  # noqa: E402  (Kite's answers in one shape)

check, ticket = guardian.check, guardian.ticket
LOGIN = "https://kite.zerodha.com/connect/login?v=3&api_key=%s"
PERSONAL = {"user_id", "user_name", "user_shortname", "email", "avatar_url", "placed_by", "pan", "phone", "mobile",
            "bank_account", "account_id", "dp_id", "user_type", "broker", "meta"}


ENV_FILE = ".env"   # in the trading folder: KITE_API_KEY=... and KITE_API_SECRET=... (kite_setup.py --remember)
ENV_KEYS = ("KITE_API_KEY", "KITE_API_SECRET")


class SetupError(Exception):
    pass


def read_env(path=ENV_FILE):
    """KITE_API_KEY and KITE_API_SECRET from the trading folder's .env ({} when there is none). Lines are KEY=value
    (an `export ` before it, quotes around the value and # comments are fine); other keys are ignored. A file that
    other users can read is refused: the secret in it may have been seen."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return {}
    if mode & 0o077:
        raise SetupError("%s can be read by other users of this Mac: chmod 600 %s (and if anyone may have read it, "
                         "regenerate the secret at developers.kite.trade)" % (path, path))
    found = {}
    try:
        with open(path) as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise SetupError("could not read %s (%s)" % (path, getattr(e, "strerror", None) or e))
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in ENV_KEYS:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found[key] = value
    return found


def remember(api_key, secret, path=ENV_FILE):
    """Keep the app's key and secret in .env, readable by you only (made so before anything is written)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("# your Kite Connect app (developers.kite.trade), kept by kite_setup.py --remember.\n"
                 "# Readable by you only. Never share it, paste it into a chat or commit it; rm it to forget.\n"
                 "KITE_API_KEY=%s\nKITE_API_SECRET=%s\n" % (api_key, secret))


def request_token_of(text):
    """The request_token from what was pasted: the whole redirect address, or the token itself."""
    text = (text or "").strip()
    if "://" in text or "?" in text or "request_token=" in text:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(text).query or text.split("?", 1)[-1])
        if (q.get("status") or [""])[0] not in ("", "success"):
            raise SetupError("Kite says the login did not succeed (status=%s): log in again" % q["status"][0])
        text = (q.get("request_token") or [""])[0]
    if not re.match(r"^[A-Za-z0-9]{8,64}$", text):
        raise SetupError("that is not a request_token: paste the whole address Kite sent the browser to after the "
                         "login (it has ?request_token=... in it)")
    return text


def redact(doc):
    """Kite's answers with the personal fields taken out, for a test fixture."""
    if isinstance(doc, dict):
        return {k: ("REDACTED" if k in PERSONAL else redact(v)) for k, v in doc.items()}
    if isinstance(doc, list):
        return [redact(x) for x in doc]
    return doc


def summary(profile, positions, orders, trades):
    """Plain lines about what this account can do and holds, with nothing personal in them."""
    p = profile or {}
    ex, prods, types = (set(map(str, p.get(k) or [])) for k in ("exchanges", "products", "order_types"))
    pos, ords, others = guardian.book(positions, orders)
    pend = kitebook.pending(ords)
    nt = len(reconcile._rows(trades, "data", "trades"))
    lines = ["Kite connection: OK (profile, positions, orders and trades all answered)"]
    for label, ok in (("NSE equity", "NSE" in ex), ("intraday (MIS)", "MIS" in prods),
                      ("SL-M stop-loss orders", "SL-M" in types), ("market orders", "MARKET" in types)):
        lines.append("  %-22s %s" % (label, "yes" if ok else "NO: the guardian needs it, check the account's "
                                                              "segments and order types in Kite"))
    lines.append("  open MIS positions     %s" % (", ".join("%s %s" % (ticket._str_num(v["qty"]), s)
                                                          for s, v in sorted(pos.items())) or "none"))
    lines.append("  other positions        %s" % (", ".join(others) or "none"))
    lines.append("  pending MIS orders     %d" % len(pend))
    lines.append("  trades today           %d" % nt)
    return lines, {"nse": "NSE" in ex, "mis": "MIS" in prods, "slm": "SL-M" in types, "market": "MARKET" in types}


def main(argv=None, ask=input, ask_secret=getpass.getpass, browser=webbrowser.open, kite_cls=None, now=None):
    ap = argparse.ArgumentParser(description="Connect this trading folder to your Kite account (read-only).")
    ap.add_argument("--relogin", action="store_true", help="log in again even if today's session is there")
    ap.add_argument("--save", metavar="FILE", help="also write Kite's answers, personal fields removed")
    ap.add_argument("--no-browser", action="store_true", help="print the login address instead of opening it")
    ap.add_argument("--remember", action="store_true",
                    help="after the login works, keep the API key and secret in this folder's .env (yours only), "
                         "so the next mornings ask only for the login")
    a = ap.parse_args(argv)
    kite_cls = kite_cls or guardian.Kite
    now = now or check.parse_now(None)
    today = check.to_ist(now).date().isoformat()
    try:
        print("1. The trading folder (%s)" % os.getcwd())
        scheduler.setup()
        cfg = guardian.load_cfg(os.path.join("trader", "config.json"))
        print("   config: %s account" % ("PAPER" if cfg.get("paper", True) else "LIVE"))

        print("2. The Kite Connect app")
        session = ticket.read_json(guardian.SESSION, "Kite session", required=False) or {}
        fresh = session.get("date") == today and session.get("access_token") and not a.relogin
        if fresh:
            api_key, token = session["api_key"], session["access_token"]
            print("   today's session is already in %s: no login needed" % guardian.SESSION)
        else:
            env = read_env()
            if env:
                print("   the app's %s from %s" % (" and ".join(k[len("KITE_API_"):].lower() for k in ENV_KEYS
                                                              if env.get(k)), ENV_FILE))
            api_key = (os.environ.get("KITE_API_KEY") or env.get("KITE_API_KEY")
                       or ask("   API key (developers.kite.trade, your app): ")).strip()
            secret = (os.environ.get("KITE_API_SECRET") or env.get("KITE_API_SECRET")
                      or ask_secret("   API secret (not shown, %s): "
                                    % ("kept in %s after the login" % ENV_FILE if a.remember else "not saved"))).strip()
            if not api_key or not secret:
                raise SetupError("the app's API key and secret are both needed (developers.kite.trade)")
            print("3. The login")
            url = LOGIN % urllib.parse.quote(api_key)
            if a.no_browser or not browser(url):
                print("   open this in your browser and log in:\n   %s" % url)
            else:
                print("   your browser is opening Kite's login page; log in there")
            pasted = ask("   paste the address Kite sent the browser to (it has request_token= in it): ")
            data = kite_cls(api_key, None).session(request_token_of(pasted), secret)
            token = data["access_token"]
            guardian.save_session(guardian.SESSION, api_key, token, now)
            print("   today's session saved to %s (you only); it expires tomorrow morning" % guardian.SESSION)
            if a.remember:
                try:
                    remember(api_key, secret)
                except OSError as e:
                    raise SetupError("could not keep the key and secret in %s (%s); today's login is saved"
                                     % (ENV_FILE, e.strerror or e))
                print("   the app's key and secret kept in %s (you only): tomorrow asks only for the login"
                      % os.path.abspath(ENV_FILE))
            secret = None

        print("4. The check (read only)")
        k = kite_cls(api_key, token)
        answers = {"profile": k.profile(), "positions": k.positions(), "orders": k.orders(), "trades": k.trades()}
        lines, caps = summary(answers["profile"], answers["positions"], answers["orders"], answers["trades"])
        for line in lines:
            print("   " + line)
        if hasattr(k, "instruments"):
            ticks = guardian.load_ticks(k, today, say=lambda s: print("   " + s))
            print("   tick sizes             %s" % ("%d NSE stocks, saved to %s" % (len(ticks), kitebook.TICKS)
                                                    if ticks else "not read (live entries wait for them)"))
        if a.save:
            ticket.write_json(a.save, {"saved": today, "note": "Kite's answers, personal fields removed",
                                       "answers": redact(answers)})
            print("   Kite's answers, without your personal details, saved to %s" % a.save)
        print("")
        print("Done. Nothing was ordered, changed or cancelled. Next, in a session (Monday 9:15 to 15:30 IST):")
        print("   python3 %s run 2>&1 | tee guardian-dryrun.log      # the dry run: reads, prints, sends nothing"
              % os.path.join(HERE, "guardian.py"))
        print("Send the summary above (and that log) to Claude; never the API key, secret or token.")
        return 0 if all(caps.values()) else 1
    except (SetupError, guardian.GuardianError, guardian.KiteError, ticket.TicketError) as e:
        print("kite_setup: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
