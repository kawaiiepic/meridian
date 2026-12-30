"""Media cards: controls in the sidebar for whatever other tabs are playing."""
import json

from gi.repository import GLib, Gtk, WebKit

from . import engine
from .gopass import FOCUS_JS
from .widgets import box, icon_button, label

WORLD = "meridian"

# Runs in the page itself, because only there can the site's own previous/next
# handlers be seen. It just remembers them and calls them when asked.
PAGE_JS = r"""
(() => {
  const session = navigator.mediaSession;
  if (!session) return;
  const original = session.setActionHandler, handlers = {};
  session.setActionHandler = function (action, handler) {
    if (action === 'nexttrack' || action === 'previoustrack') {
      handlers[action] = handler;
      document.dispatchEvent(new Event('meridian-media-' + (handler ? 'on-' : 'off-') + action));
    }
    return original.call(session, action, handler);
  };
  for (const action of ['nexttrack', 'previoustrack'])
    document.addEventListener('meridian-media-do-' + action,
      () => handlers[action] && handlers[action]({action}));
})()
"""

# Runs in an isolated world: pages can neither call it nor fake its messages.
WATCH_JS = r"""
(() => {
  let media = null, dismissed = false, last = '', pip = null;
  const can = {nexttrack: false, previoustrack: false};
  const post = o => {
    const s = JSON.stringify(o);
    if (s !== last) { last = s; window.webkit.messageHandlers.media.postMessage(s); }
  };
  const send = () => {
    if (!media || dismissed) return;
    if (!media.isConnected || !media.currentSrc) { media = null; post(null); return; }
    const info = navigator.mediaSession && navigator.mediaSession.metadata;
    post({title: (info && info.title) || document.title || location.hostname,
          artist: (info && info.artist) || location.hostname.replace(/^www\./, ''),
          paused: media.paused, muted: media.muted || media.volume === 0,
          ratio: media.videoWidth ? media.videoWidth / media.videoHeight : 0,
          time: Math.floor(media.currentTime),
          duration: isFinite(media.duration) ? Math.floor(media.duration) : 0,
          next: can.nexttrack, previous: can.previoustrack});
  };
  for (const action of Object.keys(can)) {
    document.addEventListener('meridian-media-on-' + action, () => { can[action] = true; send(); });
    document.addEventListener('meridian-media-off-' + action, () => { can[action] = false; send(); });
  }
  const consider = e => {
    const m = e.target;
    if (!(m instanceof HTMLMediaElement)) return;
    // Silent previews, background loops and short sound effects are not worth a card.
    const real = !m.muted && m.volume > 0 && !(m.duration < 5);
    if (m !== media && !pip && !m.paused && real) { media = m; dismissed = false; }
    if (m === media) {
      if (e.type === 'play') dismissed = false;
      send();
    }
  };
  for (const type of ['play', 'playing', 'pause', 'timeupdate', 'durationchange', 'volumechange', 'seeked', 'ended', 'resize'])
    document.addEventListener(type, consider, true);
  document.addEventListener('emptied', () => setTimeout(send, 1500), true);
  window.meridianMedia = (command, value) => {
    if (!media) return;
    if (command === 'toggle') media.paused ? media.play().catch(() => 0) : media.pause();
    else if (command === 'mute') {
      if (media.muted || media.volume === 0) { media.muted = false; if (!media.volume) media.volume = 1; }
      else media.muted = true;
    }
    else if (command === 'seek') media.currentTime = value;
    else if (command === 'dismiss') { media.pause(); dismissed = true; last = ''; }
    else if (command === 'pause') media.pause();
    else document.dispatchEvent(new Event('meridian-media-do-' + command));
  };

  // Picture in Picture, see pip.py. The video is shown as a popover: that puts it above
  // the whole page and frees it from whatever its surroundings clip, move or fade,
  // without taking it out of its place, which would interrupt it.
  const FILL = `
    [data-meridian-pip] { all: unset; display: block !important; position: fixed !important;
      inset: 0 !important; margin: 0 !important; padding: 0 !important; border: 0 !important;
      width: 100vw !important; height: 100vh !important; min-width: 0 !important; min-height: 0 !important;
      max-width: none !important; max-height: none !important; transform: none !important;
      translate: none !important; scale: none !important; rotate: none !important;
      object-fit: contain !important; object-position: center !important; background: #000 !important;
      opacity: 1 !important; visibility: visible !important; filter: none !important;
      clip-path: none !important; mask: none !important; border-radius: 0 !important;
      transition: none !important; animation: none !important; }
    :root { overflow: hidden !important; }
    [data-meridian-pip]::backdrop { background: #000 !important; }`;
  const biggest = () => {
    const size = v => { const r = v.getBoundingClientRect(); return r.width * r.height; };
    return [...document.querySelectorAll('video')].filter(v => v.videoWidth && size(v))
      .sort((a, b) => a.paused - b.paused || size(b) - size(a))[0];
  };
  const leave = () => {
    const {video, root, sheet, popover, controls, x, y} = pip;
    pip = null;
    try { video.hidePopover(); } catch {}
    popover === null ? video.removeAttribute('popover') : video.setAttribute('popover', popover);
    video.removeAttribute('data-meridian-pip');
    video.controls = controls;
    root.adoptedStyleSheets = [...root.adoptedStyleSheets].filter(s => s !== sheet);
    // The page gets its old size back a moment later, and may have moved until then.
    const back = () => scrollTo({left: x, top: y, behavior: 'instant'});
    back(); setTimeout(back, 120); setTimeout(back, 400);
  };
  window.meridianPip = on => {
    if (!on) { if (pip) leave(); return ''; }
    const video = media instanceof HTMLVideoElement && media.videoWidth && media.isConnected ? media : biggest();
    if (!video || pip) return '';
    const root = video.getRootNode(), sheet = new CSSStyleSheet();
    sheet.replaceSync(FILL);
    pip = {video, root, sheet, popover: video.getAttribute('popover'), controls: video.controls, x: scrollX, y: scrollY};
    root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
    video.controls = false;
    video.setAttribute('data-meridian-pip', '');
    video.setAttribute('popover', 'manual');
    try { video.showPopover(); } catch { leave(); return ''; }
    media = video; dismissed = false; last = ''; send();
    // Gone from the page, or closed by it: nothing left to show.
    const ours = pip;
    const watch = setInterval(() => {
      if (pip !== ours) return clearInterval(watch);
      if (video.isConnected && video.matches(':popover-open')) return;
      clearInterval(watch); leave();
      window.webkit.messageHandlers.media.postMessage('"pip-over"');
    }, 500);
    return String(video.videoWidth / video.videoHeight);
  };
})()
"""


# Says once that something was typed or chosen, in any frame. Such a page is
# never put to sleep, see sleep.py.
EDIT_JS = r"""
addEventListener('input', function heard(e) {
  if (!e.isTrusted) return;
  removeEventListener('input', heard, true);
  window.webkit.messageHandlers.edited.postMessage('');
}, true);
"""


def install(manager):
    """Set up one tab's content manager. Each tab has its own, which is how a
    message is known to belong to that tab."""
    add_scripts(manager)
    manager.register_script_message_handler("media", WORLD)
    manager.register_script_message_handler("edited", WORLD)
    manager.register_script_message_handler("login", WORLD)


def add_scripts(manager):
    top, start = WebKit.UserContentInjectedFrames.TOP_FRAME, WebKit.UserScriptInjectionTime.START
    manager.add_script(WebKit.UserScript.new_for_world(WATCH_JS, top, start, WORLD, None, None))
    manager.add_script(WebKit.UserScript.new_for_world(
        EDIT_JS, WebKit.UserContentInjectedFrames.ALL_FRAMES, start, WORLD, None, None))
    manager.add_script(WebKit.UserScript.new_for_world(FOCUS_JS, top, start, WORLD, None, None))
    manager.add_script(WebKit.UserScript.new(PAGE_JS, top, start, None, None))


def clock(seconds):
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class MediaCard(Gtk.Box):
    __gtype_name__ = "MeridianMediaCard"

    def __init__(self, win, tab):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["media"])
        self.tab = tab
        self._seek_id = 0
        self._target = 0

        def command(name):
            return lambda: tab.media_command(name)
        self.title = label(css=("mediatitle",))
        self.artist = label(css=("dim", "small"))
        go = Gtk.Button(child=box(self.title, self.artist, vertical=True), hexpand=True,
                        tooltip_text="Go to this tab", css_classes=["mediago"])
        go.connect("clicked", lambda *_: win.select(tab))
        close = icon_button("close", "Stop and hide", command("dismiss"), size=12, weight=2)
        close.set_valign(Gtk.Align.START)

        self.now, self.total = label(css=("small",), ellipsize=False), label(css=("small",), ellipsize=False)
        self.scale = Gtk.Scale(hexpand=True, draw_value=False, css_classes=["seek"])
        self.scale.update_property([Gtk.AccessibleProperty.LABEL], ["Position"])
        self.scale.connect("change-value", self._seek)
        self.times = box(self.now, self.scale, self.total, spacing=8)
        self.details = Gtk.Revealer(
            child=box(box(go, close, spacing=4), self.times, vertical=True, spacing=5, css=("mediadetails",)),
            transition_type=Gtk.RevealerTransitionType.SLIDE_UP, transition_duration=180)

        self.prev = icon_button("prev", "Previous", command("previoustrack"), size=17)
        self.play = icon_button("play", "Play", command("toggle"), size=19)
        self.next = icon_button("next", "Next", command("nexttrack"), size=17)
        self.mute = icon_button("speaker", "Mute", command("mute"), size=17)
        self.pip = icon_button("pip", "Picture in Picture", tab.toggle_pip, size=17)
        controls = box(self.prev, self.play, self.next, self.mute, self.pip, homogeneous=True)
        self.append(self.details)
        self.append(controls)
        self.update()

    def update(self):
        m = self.tab.media
        self.title.set_label(m["title"])
        self.artist.set_label(m["artist"])
        self.set_tooltip_text(None if self.details.get_reveal_child() else m["title"])
        self.play.get_child().set_name_("play" if m["paused"] else "pause")
        self.play.set_tooltip_text("Play" if m["paused"] else "Pause")
        self.mute.get_child().set_name_("muted" if m["muted"] else "speaker")
        self.mute.set_tooltip_text("Unmute" if m["muted"] else "Mute")
        self.prev.set_sensitive(m["previous"])
        self.next.set_sensitive(m["next"])
        self.pip.set_visible(bool(m.get("ratio")))
        self.pip.set_tooltip_text("Leave Picture in Picture" if self.tab.pip else "Picture in Picture")
        live = not m["duration"]
        self.scale.set_visible(not live)
        self.now.set_label("Live" if live else clock(m["time"]))
        self.total.set_label("" if live else clock(m["duration"]))
        if not live and not self._seek_id:
            self.scale.set_range(0, m["duration"])
            self.scale.set_value(m["time"])

    def _seek(self, _scale, _scroll, value):
        """Follow the handle, but only ask the page to jump once it settles."""
        duration = self.tab.media["duration"] if self.tab.media else 0
        self._target = max(0, min(value, duration))
        self.now.set_label(clock(self._target))

        def jump():
            self._seek_id = 0
            self.tab.media_command("seek", self._target)
            return False
        if self._seek_id:
            GLib.source_remove(self._seek_id)
        self._seek_id = GLib.timeout_add(150, jump)
        return False

    def drop(self):
        if self._seek_id:
            GLib.source_remove(self._seek_id)
            self._seek_id = 0


class MediaStack(Gtk.Box):
    """A single row of controls with the other cards tucked behind it. Hovering
    fans them out into full cards."""
    __gtype_name__ = "MeridianMediaStack"

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, visible=False, css_classes=["mediastack"])
        self.win, self.cards, self.open = win, {}, False
        self._timer = 0
        self.peeks = [box(css=("peek", f"peek{n}")) for n in (2, 1)]
        for p in self.peeks:
            self.append(p)
        # Kept at the bottom, so the controls stay put while cards open above them.
        self.list = box(vertical=True, valign=Gtk.Align.END)
        self.scroll = Gtk.ScrolledWindow(
            child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.EXTERNAL, propagate_natural_height=True,
            max_content_height=390)
        self.append(self.scroll)
        hover = Gtk.EventControllerMotion()
        hover.connect("enter", lambda *_: self._fan(True))
        hover.connect("leave", lambda *_: self._fan(False))
        self.add_controller(hover)
        # Keyboard users get the full cards too.
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda *_: self._fan(True))
        focus.connect("leave", lambda *_: self._fan(False))
        self.add_controller(focus)

    def _fan(self, on):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if on:
            self._set_open(True)
        else:
            def close():
                self._timer = 0
                self._set_open(False)
                return False
            self._timer = GLib.timeout_add(300, close)

    def _set_open(self, on):
        if self.open != on:
            self.open = on
            self.sync()

    def sync(self):
        """The tab being looked at has its own controls, so it gets no card."""
        tabs = [t for t in self.win.tabs if t.media and t is not self.win.active]
        tabs.sort(key=lambda t: t.media_order)       # latest last, nearest the bottom
        for t in [t for t in self.cards if t not in tabs]:
            card = self.cards.pop(t)
            card.drop()
            self.list.remove(card.holder)
        prev = None
        for t in tabs:
            if t not in self.cards:
                card = self.cards[t] = MediaCard(self.win, t)
                card.holder = Gtk.Revealer(child=card, transition_duration=180,
                                           transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
                self.list.append(card.holder)
            card = self.cards[t]
            if card.holder.get_prev_sibling() is not prev:
                self.list.reorder_child_after(card.holder, prev)
            prev = card.holder
            card.holder.set_reveal_child(self.open or t is tabs[-1])
            card.details.set_reveal_child(self.open)
            card.update()
        # A scrollbar has a minimum height, taller than a collapsed card.
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC
                               if self.open and len(tabs) > 3 else Gtk.PolicyType.EXTERNAL)
        for n, p in zip((2, 1), self.peeks):
            p.set_visible(not self.open and len(tabs) > n)
        self.set_visible(bool(tabs))

    def drop(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        for card in self.cards.values():
            card.drop()


def parse(value):
    """A message from WATCH_JS, or None when there is nothing to show."""
    try:
        m = json.loads(engine.text(value))
    except ValueError:
        return None
    return m if isinstance(m, dict) or m == "pip-over" else None
