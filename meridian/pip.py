"""Picture in Picture: a tab's video in a small window of its own.

WebKitGTK has none, so the tab's page itself moves to the small window, with its
video laid over everything else (see WATCH_JS in media.py). The tab shows a note
meanwhile. Nothing is copied or reloaded, so any video that plays can do this.
"""
from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk

from .media import clock
from .widgets import Icon, box, icon_button, label

TITLE = "Picture-in-Picture"         # window rules usually look for this one


class Shrunk(Gtk.Widget):
    """Shows the page at up to twice the size it has room for, scaled down, so that
    a small window disturbs the page's layout and picture quality less."""
    __gtype_name__ = "MeridianShrunk"

    def __init__(self, view, ratio):
        super().__init__(hexpand=True, vexpand=True, overflow=Gtk.Overflow.HIDDEN)
        self.view, self.ratio = view, ratio
        self.full = max(view.get_width(), 640)
        view.set_can_target(False)
        view.set_parent(self)

    def do_measure(self, orientation, for_size):
        self.view.measure(orientation, -1)
        return 0, 0, -1, -1

    def do_size_allocate(self, width, height, _baseline):
        w = max(1, min(width, height * self.ratio))
        h = w / self.ratio
        page = round(max(w, min(2 * w, self.full)))
        move = Gsk.Transform().translate(Graphene.Point().init((width - w) / 2, (height - h) / 2))
        self.view.allocate(page, max(1, round(page / self.ratio)), -1, move.scale(w / page, w / page))

    def release(self):
        self.view.unparent()
        self.view.set_can_target(True)
        self.view = None


class PipWindow(Gtk.Window):
    __gtype_name__ = "MeridianPip"

    def __init__(self, tab, ratio):
        super().__init__(title=TITLE, default_width=480, default_height=round(480 / ratio),
                         css_classes=["meridian", "dark", "pip"])
        self.tab, self._seek_id = tab, 0
        self.set_size_request(240, 135)
        self.set_titlebar(Gtk.Box(visible=False))
        if not tab.store.pref("own_frame"):
            self.add_css_class("plain-frame")
        self.shrunk = Shrunk(tab.view, ratio)

        self.play = icon_button("pause", "Pause", lambda: tab.media_command("toggle"), size=26,
                                css=("tool", "bigplay"))
        self.time = label(css=("small",), ellipsize=False)
        self.scale = Gtk.Scale(hexpand=True, draw_value=False, css_classes=["seek"])
        self.scale.update_property([Gtk.AccessibleProperty.LABEL], ["Position"])
        self.scale.connect("change-value", self._seek)
        self.mute = icon_button("speaker", "Mute", lambda: tab.media_command("mute"), size=16)
        top = Gtk.CenterBox(
            start_widget=icon_button("close", "Stop and close", lambda: tab.end_pip(pause=True), size=14, weight=2),
            end_widget=icon_button("tabs", "Back to tab", self.back, size=16))
        controls = Gtk.CenterBox(orientation=Gtk.Orientation.VERTICAL, start_widget=top,
                                 center_widget=box(self.play, halign=Gtk.Align.CENTER),
                                 end_widget=box(self.time, self.scale, self.mute, spacing=6))
        # The whole picture can be dragged to move the window.
        self.controls = Gtk.Revealer(child=Gtk.WindowHandle(child=controls, css_classes=["pipcontrols"]),
                                     transition_type=Gtk.RevealerTransitionType.CROSSFADE, transition_duration=140)
        root = Gtk.Overlay(child=self.shrunk)
        root.add_overlay(Gtk.WindowHandle())        # still there while the controls are hidden
        root.add_overlay(self.controls)
        self.set_child(root)
        hover = Gtk.EventControllerMotion()
        hover.connect("enter", lambda *_: self.controls.set_reveal_child(True))
        hover.connect("leave", lambda *_: self.controls.set_reveal_child(False))
        self.add_controller(hover)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.connect("close-request", lambda *_: tab.end_pip(pause=True) or True)
        self.update()

    def back(self):
        tab = self.tab
        tab.end_pip()
        tab.win.select(tab)
        tab.win.present()

    def _key(self, _c, key, _code, _mods):
        m = self.tab.media
        if key in (Gdk.KEY_space, Gdk.KEY_k):
            self.tab.media_command("toggle")
        elif key in (Gdk.KEY_Left, Gdk.KEY_Right) and m and m["duration"]:
            step = 5 if key == Gdk.KEY_Right else -5
            self.tab.media_command("seek", max(0, min(m["time"] + step, m["duration"])))
        elif key == Gdk.KEY_m:
            self.tab.media_command("mute")
        elif key == Gdk.KEY_Escape:
            self.back()
        else:
            return False
        return True

    def _seek(self, _scale, _scroll, value):
        def jump():
            self._seek_id = 0
            self.tab.media_command("seek", value)
            return False
        if self._seek_id:
            GLib.source_remove(self._seek_id)
        self._seek_id = GLib.timeout_add(150, jump)
        return False

    def update(self):
        m = self.tab.media
        if not m:
            return
        if m.get("ratio") and abs(m["ratio"] - self.shrunk.ratio) > .01:
            self.shrunk.ratio = m["ratio"]
            self.shrunk.queue_allocate()
        self.play.get_child().set_name_("play" if m["paused"] else "pause")
        self.play.set_tooltip_text("Play" if m["paused"] else "Pause")
        self.mute.get_child().set_name_("muted" if m["muted"] else "speaker")
        self.mute.set_tooltip_text("Unmute" if m["muted"] else "Mute")
        live = not m["duration"]
        self.scale.set_visible(not live)
        self.time.set_label("Live" if live else f"{clock(m['time'])} / {clock(m['duration'])}")
        self.time.set_hexpand(live)
        if not live and not self._seek_id:
            self.scale.set_range(0, m["duration"])
            self.scale.set_value(m["time"])

    def drop(self):
        """Gives the page back and goes away."""
        if self._seek_id:
            GLib.source_remove(self._seek_id)
            self._seek_id = 0
        self.shrunk.release()
        self.destroy()


def note(tab):
    """What the tab shows in place of its page."""
    back = Gtk.Button(label="Bring It Back", css_classes=["text"], halign=Gtk.Align.CENTER)
    back.connect("clicked", lambda *_: tab.end_pip())
    return box(Icon("pip", 44, 1.1), label("This video is playing in Picture in Picture.", xalign=.5), back,
               vertical=True, spacing=14, css=("pipnote",), hexpand=True, vexpand=True,
               halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
