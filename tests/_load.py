"""Load a tool from a skill folder (the folder names have hyphens, so they are not packages).

A tool is imported under its own name (ticket, check, edge), with its folder on sys.path, exactly as the tools import
one another. So there is one module object per tool in the whole test run: a test and the tool it drives share the
same classes (TicketError, ...) and the same module state, as they do when the pack runs."""

import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures")


def folder_path(folder):
    """A skill folder: at the root (the NSE pack) or inside a second plugin (congress-trades)."""
    for base in (ROOT, os.path.join(ROOT, "congress-trades")):
        if os.path.isdir(os.path.join(base, folder)):
            return os.path.join(base, folder)
    return os.path.join(ROOT, folder)


def load(folder, name):
    path = folder_path(folder)
    if path not in sys.path:
        sys.path.insert(0, path)
    mod = importlib.import_module(name)
    where = os.path.dirname(os.path.abspath(mod.__file__))
    if where != path:
        raise ImportError("%s resolved to %s, not %s: two tools share a name" % (name, where, path))
    return mod
