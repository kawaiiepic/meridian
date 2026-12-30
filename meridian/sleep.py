"""Frees the memory of tabs nobody has looked at for a while.

A sleeping tab is like one restored from the last session: it keeps its place in
the sidebar and loads again when selected. Pages that would lose something by
that are left alone.
"""
import json
import time

from gi.repository import WebKit

from . import engine
from .media import WORLD

AFTER = 15 * 60

# Short silent loops, such as animated banners, do not count as watching.
ASK_JS = """JSON.stringify({
  playing: [...document.querySelectorAll('video, audio')].some(m =>
    !m.paused && !m.ended && !m.loop && !(m.duration < 5)),
  scroll: Math.round(scrollY)})"""


def idle(tab, now):
    """Whether a tab could sleep, as far as can be told without asking the page."""
    v, off = tab.view, WebKit.MediaCaptureState.NONE
    return not (
        tab is tab.win.active or tab.closed or tab.pin or tab.pip or tab.edited or tab.error_for
        or now - tab.last_used < AFTER
        or not tab.address.startswith(("http://", "https://"))
        or v.is_playing_audio() or tab.media and not tab.media.get("paused")
        or v.get_camera_capture_state() != off or v.get_microphone_capture_state() != off
        or v.get_display_capture_state() != off or v.get_inspector().get_web_view())


def sweep(app):
    if not app.store.pref("sleep_tabs"):
        return
    now, families = time.monotonic(), {}
    for win in app.windows:
        for tab in win.tabs:
            if not tab.pending and tab.address:
                families.setdefault(tab.family, []).append(tab)
    # Tabs opened from one another can share a process, so they sleep together or not at all.
    for tabs in families.values():
        if all(idle(t, now) for t in tabs):
            _ask(app, tabs)


def _ask(app, tabs):
    answers = {}

    def answered(view, result, tab):
        try:
            answers[tab] = json.loads(engine.text(view.evaluate_javascript_finish(result)))
        except Exception:       # it navigated or broke meanwhile: leave the whole family alone
            answers[tab] = {"playing": True}
        if len(answers) < len(tabs):
            return
        now = time.monotonic()
        family = [t for w in app.windows for t in w.tabs if t.family == tab.family and not t.pending and t.address]
        if set(family) <= set(tabs) and all(idle(t, now) and not answers[t]["playing"] for t in family):
            for t in family:
                t.sleep(answers[t]["scroll"])

    for tab in tabs:
        tab.view.evaluate_javascript(ASK_JS, -1, WORLD, None, None, answered, tab)
