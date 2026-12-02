import json
import os
import re
import unittest

from _load import ROOT

# v3, the NSE day-trading pack: ten skill folders at the root; the US-only Pelosi Tracker is its own plugin
SKILLS = ["trader-scanner", "trader-news", "trader-entry", "trader-exit", "trader-timemachine",
          "trader-risk", "trader-budget", "trader-broker", "trader-alerts", "trader-analyst"]
CONGRESS = os.path.join(ROOT, "congress-trades")
ABOUT = ("10 Claude skills for day trading NSE stocks: scan thousands of charts, track breaking news, time every "
         "entry and exit, and replay every outcome before you risk a rupee.")
# skills on the way to an order carry the safety block
ORDER_PATH = ["trader-scanner", "trader-entry", "trader-exit", "trader-timemachine", "trader-budget",
              "trader-risk", "trader-broker", "trader-alerts", os.path.join("congress-trades", "trader-pelosi")]
V1_ONLY = ["trader-copycat", "trader-screener", "trader-tax", "trader-rebalance"]
MAX_FUNCTION_LINES = 80
# the functions over the limit when it came in, held at their length then: they may only shrink
LONG_FUNCTIONS = {
    "congress-trades/trader-pelosi/ptr.py:parse_ptr_text": 84, "trader-broker/daily.py:report": 92,
    "trader-broker/guardrules.py:validate": 85, "trader-broker/reconcile.py:reconcile": 92,
    "trader-entry/entry.py:watch_loop": 85, "trader-scanner/morning.py:brief": 95,
    "trader-scanner/scan.py:cmd_orb": 82, "trader-timemachine/openclose.py:openclose_report": 90,
    "trader-timemachine/swing.py:swing_report": 85
}


def frontmatter(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return (m.group(1) if m else ""), text


# a checkout's own clutter (Finder's .DS_Store, an editor's or Claude Code's local folders) is not the repo
LOCAL = (".pytest_cache", ".ruff_cache", "__pycache__", ".venv", "venv", ".DS_Store", ".claude", ".remember", ".idea",
         ".vscode")


def every_text_file():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d != ".git" and d not in LOCAL]
        for f in files:
            if f.endswith((".md", ".py", ".json", ".csv", ".txt", ".xml")) or f == "LICENSE":
                yield os.path.join(base, f)


class Repo(unittest.TestCase):
    def test_ten_skill_folders_at_the_root_and_the_pelosi_plugin(self):
        found = sorted(d for d in os.listdir(ROOT)
                       if os.path.isfile(os.path.join(ROOT, d, "SKILL.md")))
        self.assertEqual(found, sorted(SKILLS))
        self.assertTrue(os.path.isfile(os.path.join(CONGRESS, "trader-pelosi", "SKILL.md")))

    def test_root_matches_the_reel(self):
        root = sorted(d for d in os.listdir(ROOT) if not d.startswith(".git") and d not in LOCAL)
        self.assertEqual(root, sorted([".claude-plugin", "CHANGELOG.md", "LICENSE", "README.md", "congress-trades", "core",
                                       "docker", "ops", "tests", "trader"] + SKILLS))
        # trader/ ships NSE's lists only: personal config and state stay out of git
        self.assertEqual(sorted(os.listdir(os.path.join(ROOT, "trader"))), ["banknifty.txt", "nifty100.txt", "nifty50.txt", "sectors.json"])

    def test_frontmatter_name_and_description(self):
        for s in SKILLS + [os.path.join("congress-trades", "trader-pelosi")]:
            fm, text = frontmatter(os.path.join(ROOT, s, "SKILL.md"))
            self.assertIn("name: %s\n" % os.path.basename(s), fm + "\n", s)
            self.assertRegex(fm, r"description: ", s)
            self.assertGreater(len(fm), 200, "%s description is too thin" % s)
            self.assertGreater(len(text.splitlines()), 60, s)

    def test_order_path_skills_carry_the_safety_rule(self):
        for s in ORDER_PATH:
            _, text = frontmatter(os.path.join(ROOT, s, "SKILL.md"))
            low = " ".join(text.lower().split())
            self.assertIn("not financial advice", low, s)
            self.assertIn("yes", low, s)

    def test_plugin_manifest_points_at_the_root_skills(self):
        with open(os.path.join(ROOT, ".claude-plugin", "plugin.json")) as fh:
            plugin = json.load(fh)
        self.assertEqual(plugin["name"], "day-trader-skill-india")
        self.assertEqual(plugin["skills"], "./")
        self.assertEqual(plugin["description"], ABOUT)
        with open(os.path.join(ROOT, ".claude-plugin", "marketplace.json")) as fh:
            market = json.load(fh)
        self.assertEqual(market["name"], "day-trader-skill-india")
        self.assertEqual(market["plugins"][0]["name"], "day-trader-skill-india")
        self.assertEqual(market["plugins"][0]["version"], plugin["version"])
        self.assertRegex(plugin["version"], r"^\d+\.\d+\.\d+$")              # a plain semver: releases are v<it>
        # the second plugin, the US-only Pelosi Tracker
        congress = [p for p in market["plugins"] if p["name"] == "congress-trades"][0]
        self.assertEqual(congress["source"], "./congress-trades")
        with open(os.path.join(CONGRESS, ".claude-plugin", "plugin.json")) as fh:
            self.assertEqual(json.load(fh)["name"], "congress-trades")
        # the pack's MCP server, started by Claude Code from the plugin
        mcp = plugin["mcpServers"]["day-trader-india"]
        self.assertEqual(mcp["args"], ["${CLAUDE_PLUGIN_ROOT}/core/mcp_server.py"])
        self.assertFalse(os.path.exists(os.path.join(ROOT, ".mcp.json")))   # not a project server for repo devs
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
            self.assertIn("## %s" % plugin["version"], fh.read())

    def test_readme_carries_the_reel_copy(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            readme = " ".join(fh.read().split())
        self.assertTrue(readme.startswith("# The Day Trader skill"))
        for line in (ABOUT,
                     "https://github.com/Souradeep028/day-trader-skill-india install skill",
                     "/plugin marketplace add Souradeep028/day-trader-skill-india",
                     "/plugin install day-trader-skill-india@day-trader-skill-india",
                     "## Fine print"):
            self.assertIn(line, readme)
        for s in SKILLS + ["trader-pelosi"]:
            self.assertIn("/" + s, readme, s)

    def test_no_em_dashes_and_no_personal_email(self):
        for path in every_text_file():
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            rel = os.path.relpath(path, ROOT)
            if not rel.startswith(os.path.join("tests", "fixtures")):  # fixtures are real data, kept as published
                self.assertNotIn("\u2014", text, rel)
            self.assertNotIn("jakeschincariol" + "@" + "gmail.com", text, rel)  # built, so this file passes too

    def test_no_v1_only_skill_is_left_behind(self):
        for path in every_text_file():
            rel = os.path.relpath(path, ROOT)
            if rel.startswith("tests" + os.sep) or rel == "README.md":
                continue  # the README points v1 users to the v1 commit
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            for old in V1_ONLY:
                self.assertNotIn(old, text, rel)

    def test_every_tool_runs_on_python_3_8(self):
        # no 3.9+ only modules or syntax in the tools (the README promises 3.8)
        for s in SKILLS + ["core", os.path.join("congress-trades", "trader-pelosi")]:
            folder = os.path.join(ROOT, s)
            for f in os.listdir(folder):
                if not f.endswith(".py"):
                    continue
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    src = fh.read()
                for bad in ("import zoneinfo", "from zoneinfo", ".removeprefix(", ".removesuffix(",
                            "match ", "list[", "dict[", "tuple["):
                    if bad == "match ":
                        self.assertNotRegex(src, r"(?m)^\s+match \w+.*:$", "%s/%s" % (s, f))
                    elif bad.endswith("["):
                        self.assertNotRegex(src, r"(?<![\w.])%s" % re.escape(bad), "%s/%s" % (s, f))
                    else:
                        self.assertNotIn(bad, src, "%s/%s" % (s, f))

    def test_every_tool_starts_on_this_python(self):
        # each tool's command line builds and --help exits 0 on the Python running the tests. Newer Pythons check
        # more (3.14's argparse refuses a bare % in a help string), and the daily run may use a newer one than the
        # Docker image, so tests/all_pythons.sh runs the suite on every Python installed here
        import subprocess
        import sys
        for s in SKILLS + ["core", os.path.join("congress-trades", "trader-pelosi")]:
            folder = os.path.join(ROOT, s)
            for f in sorted(os.listdir(folder)):
                path = os.path.join(folder, f)
                if not f.endswith(".py"):
                    continue
                with open(path, encoding="utf-8") as fh:
                    if "argparse" not in fh.read():
                        continue
                r = subprocess.run([sys.executable, path, "--help"], capture_output=True, text=True, cwd=ROOT,
                                   timeout=60)
                self.assertEqual(r.returncode, 0, "%s/%s --help: %s" % (s, f, r.stderr[-400:]))

    def test_day_trading_limits_ship_in_the_example_config(self):
        with open(os.path.join(ROOT, "trader-budget", "config.example.json")) as fh:
            cfg = json.load(fh)
        for k in ("max_loss_per_trade_inr", "max_daily_loss_inr", "max_trades_per_day",
                  "min_reward_risk", "require_stop", "no_entries_after", "flat_by"):
            self.assertIn(k, cfg, k)
        self.assertIs(cfg["require_stop"], True)
        self.assertIs(cfg.get("allow_short", False), False)
        self.assertIs(cfg.get("allow_margin", False), False)
        self.assertEqual((cfg["exchange"], cfg["product"], cfg["intraday_leverage"]), ("NSE", "MIS", 1))
        self.assertLess(cfg["flat_by"], "15:20")           # before Zerodha squares off MIS positions itself
        self.assertLess(cfg["no_entries_after"], cfg["flat_by"])

    def test_paper_trading_is_the_default(self):
        with open(os.path.join(ROOT, "trader-budget", "config.example.json")) as fh:
            cfg = json.load(fh)
        self.assertIs(cfg["paper"], True)
        self.assertIs(cfg.get("allow_options", False), False)


class SharedTables(unittest.TestCase):
    """The NSE calendar, the tick sizes and the charges live once, in core/; every skill reads them from there."""

    def test_one_copy_only(self):
        for s in SKILLS:
            folder = os.path.join(ROOT, s)
            for f in os.listdir(folder):
                if not f.endswith(".py"):
                    continue
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    src = fh.read()
                for table in (r"(?m)^NSE_HOLIDAYS = \{", r"(?m)^CHARGES = \{", r"(?m)^TICKS = \(\(", r'"2026-01-26": '):
                    found = re.search(table, src)
                    self.assertIsNone(found, "%s/%s keeps its own copy (%s)" % (s, f, table))

    def test_the_holiday_lists_match(self):
        from _load import load
        mods = [load("trader-alerts", "alerts"), load("trader-entry", "entry"), load("trader-risk", "riskbase"),
                load("trader-scanner", "scan")]
        for m in mods[1:]:
            self.assertEqual(m.NSE_HOLIDAYS, mods[0].NSE_HOLIDAYS, m.__name__)
            self.assertEqual(m.CALENDAR_YEARS, mods[0].CALENDAR_YEARS, m.__name__)

    def test_the_intraday_charges_match(self):
        from _load import load
        mods = [load("trader-budget", "size"), load("trader-risk", "riskbase"), load("trader-broker", "orderticket"),
                load("trader-timemachine", "timemachine"), load("trader-timemachine", "edge")]
        for m in mods[1:]:
            self.assertEqual(m.CHARGES, mods[0].CHARGES, m.__name__)

    def test_no_function_grows_past_its_limit(self):
        # a function over MAX_FUNCTION_LINES is hard to review and to test one rule at a time (check() was 616
        # lines). The ones over it when the limit came in are held at their length then: they may only shrink,
        # and drop off the list once under the limit
        import ast
        found = {}
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in LOCAL and not d.startswith(".") and d != "tests"]
            for f in files:
                if not f.endswith(".py"):
                    continue
                path = os.path.join(base, f)
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
                for n in ast.walk(tree):
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        found["%s:%s" % (rel, n.name)] = max(found.get("%s:%s" % (rel, n.name), 0),
                                                            n.end_lineno - n.lineno + 1)
        over = {k: v for k, v in found.items() if v > MAX_FUNCTION_LINES}
        for k, v in sorted(over.items()):
            self.assertIn(k, LONG_FUNCTIONS, "%s is %d lines, over %d: split it" % (k, v, MAX_FUNCTION_LINES))
            self.assertLessEqual(v, LONG_FUNCTIONS[k], "%s grew to %d lines (held at %d): split it"
                                 % (k, v, LONG_FUNCTIONS[k]))
        gone = sorted(k for k in LONG_FUNCTIONS if k not in over)
        self.assertEqual(gone, [], "under the limit now (or gone): take them off LONG_FUNCTIONS")
        self.assertLessEqual(max(found.values()), 100, "no function over 100 lines, held or not")

    def test_one_clock(self):
        # India's time comes from core/tradercore.py (to_ist, ist_now, ist_today, ist_of_epoch): a module that
        # adds 5:30 by hand is a second clock to keep right
        hand = []
        for base, dirs, files in os.walk(ROOT):
            # ops/ is the machine's own agents, copied to ~/trading/launchd: they must keep alerting when the pinned
            # code (and its clock) is broken, so they keep their own, as the scheduler's heartbeat check does
            dirs[:] = [d for d in dirs if d not in LOCAL and not d.startswith(".") and d not in ("tests", "ops")]
            for f in files:
                path = os.path.join(base, f)
                if f.endswith(".py") and f != "tradercore.py":
                    with open(path, encoding="utf-8") as fh:
                        if re.search(r"timedelta\([^)]*hours=5, minutes=30|\b19800\b|\b330 \* 60\b", fh.read()):
                            hand.append(os.path.relpath(path, ROOT))
        self.assertEqual(hand, [])

    def test_the_docker_build_is_the_test_gate(self):
        # the image runs the whole suite before it builds; hosted CI runs it too, on every supported Python
        with open(os.path.join(ROOT, "docker", "Dockerfile")) as fh:
            df = fh.read()
        self.assertIn("RUN python3 -m unittest discover -s tests", df)
        self.assertIn("COPY --from=test /tmp/tests-passed", df)
        with open(os.path.join(ROOT, ".github", "workflows", "tests.yml")) as fh:
            ci = fh.read()
        self.assertIn("python -m unittest discover -s tests", ci)
        for v in ("3.9", "3.14"):
            self.assertIn('"%s"' % v, ci)


if __name__ == "__main__":
    unittest.main()
