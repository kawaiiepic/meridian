"""Keeps the last messages of a session, so a crash leaves something to look at.

Opened from an app menu, Meridian has nowhere to print to. Its messages, and
those of WebKit's processes, then go to ~/.cache/meridian/meridian.log. The
previous session's file is kept as meridian.log.1, or as crash.log if that
session ended without closing properly.
"""
import atexit
import faulthandler
import os
import sys
import time

LIMIT = 4 << 20
END = "-- closed normally"
_log = None


def _ended_well(path):
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - 4096))
        return END.encode() in f.read()


def start(folder):
    """Only for the first process: a second launch must leave this log alone."""
    global _log
    path = folder / "meridian.log"
    try:
        if path.exists():
            path.replace(folder / ("meridian.log.1" if _ended_well(path) else "crash.log"))
        _log = open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w", buffering=1)
    except OSError:
        return
    note("-- started, process %d" % os.getpid())
    if not sys.stderr or not sys.stderr.isatty():
        sys.stdout and sys.stdout.flush()
        os.dup2(_log.fileno(), 2)
    # Writes where each thread was, in Python and in C, on a fatal signal.
    faulthandler.enable(file=_log, all_threads=True)
    atexit.register(note, END)


def note(text):
    if _log:
        _log.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")


def trim():
    """Keeps a chatty page from filling the disk."""
    if _log and os.fstat(_log.fileno()).st_size > LIMIT:
        os.ftruncate(_log.fileno(), 0)
        note("-- log was full and started over")
