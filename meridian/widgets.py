"""Small drawing helpers and building blocks."""
import hashlib
import math

from gi.repository import Gdk, Graphene, Gsk, Gtk, Pango

# Line icons on a 20x20 grid. They are stroked in the current text colour.
ICONS = {
    "sidebar": "M5 3.8H15A2.4 2.4 0 0 1 17.4 6.2V13.8A2.4 2.4 0 0 1 15 16.2H5A2.4 2.4 0 0 1 2.6 13.8V6.2A2.4 2.4 0 0 1 5 3.8Z M8 3.8V16.2 M4.7 6.8H5.9 M4.7 9H5.9 M4.7 11.2H5.9",
    "back": "M12.4 4L6.4 10L12.4 16",
    "forward": "M7.6 4L13.6 10L7.6 16",
    "share": "M10 2.4V12 M6.9 5.3L10 2.2L13.1 5.3 M7 7.8H5.8A1.8 1.8 0 0 0 4 9.6V15.6A1.8 1.8 0 0 0 5.8 17.4H14.2A1.8 1.8 0 0 0 16 15.6V9.6A1.8 1.8 0 0 0 14.2 7.8H13",
    "puzzle": "M3.8 7.2H7.2C6.2 4.4 7.3 3.2 8.9 3.2C10.5 3.2 11.6 4.4 10.6 7.2H13.8V10.3C16.4 9.4 17.4 10.5 17.4 12C17.4 13.5 16.4 14.6 13.8 13.7V16.8H3.8Z",
    "trash": "M4 5.8H16 M8 5.6V3.8H12V5.6 M5.4 5.8L6.2 16.6H13.8L14.6 5.8 M8.6 8.8V13.6 M11.4 8.8V13.6",
    "plus": "M10 3.6V16.4 M3.6 10H16.4",
    "tabs": "M8.6 6.6H15.2A2 2 0 0 1 17.2 8.6V15.2A2 2 0 0 1 15.2 17.2H8.6A2 2 0 0 1 6.6 15.2V8.6A2 2 0 0 1 8.6 6.6Z M4 13.3A2 2 0 0 1 2.8 11.4V4.8A2 2 0 0 1 4.8 2.8H11.4A2 2 0 0 1 13.3 4",
    "reload": "M15.9 10.4A5.9 5.9 0 1 1 10 4.5H12.4 M10.1 1.9L12.7 4.5L10.1 7.1",
    "close": "M5.2 5.2L14.8 14.8 M14.8 5.2L5.2 14.8",
    "page": "M5.4 3.6H14.6A1.8 1.8 0 0 1 16.4 5.4V9A1.8 1.8 0 0 1 14.6 10.8H5.4A1.8 1.8 0 0 1 3.6 9V5.4A1.8 1.8 0 0 1 5.4 3.6Z M3.8 13.8H16.2 M3.8 16.6H11",
    "reader": "M3.6 5H16.4 M3.6 8.3H16.4 M3.6 11.6H16.4 M3.6 14.9H10.5",
    "book": "M10 5.4C8.2 4 5.6 3.7 2.8 4.1V15.2C5.6 14.8 8.2 15.1 10 16.5C11.8 15.1 14.4 14.8 17.2 15.2V4.1C14.4 3.7 11.8 4 10 5.4Z M10 5.4V16.5",
    "glasses": "M2.4 12.2A3.1 3.1 0 1 0 8.6 12.2A3.1 3.1 0 1 0 2.4 12.2Z M11.4 12.2A3.1 3.1 0 1 0 17.6 12.2A3.1 3.1 0 1 0 11.4 12.2Z M8.6 11.8C9.4 11 10.6 11 11.4 11.8 M2.5 11.4L4.6 5.2 M17.5 11.4L15.4 5.2",
    "clock": "M2.8 10A7.2 7.2 0 1 0 17.2 10A7.2 7.2 0 1 0 2.8 10Z M10 5.8V10.2L13 12",
    "star": "M10 2.8L12.2 7.4L17.2 8L13.5 11.5L14.5 16.5L10 14L5.5 16.5L6.5 11.5L2.8 8L7.8 7.4Z",
    "download": "M2.8 10A7.2 7.2 0 1 0 17.2 10A7.2 7.2 0 1 0 2.8 10Z M10 6V13.4 M7 10.6L10 13.6L13 10.6",
    "search": "M3.4 8.8A5.4 5.4 0 1 0 14.2 8.8A5.4 5.4 0 1 0 3.4 8.8Z M12.8 12.8L16.8 16.8",
    "globe": "M2.8 10A7.2 7.2 0 1 0 17.2 10A7.2 7.2 0 1 0 2.8 10Z M2.8 10H17.2 M10 2.8C5.6 7 5.6 13 10 17.2C14.4 13 14.4 7 10 2.8Z",
    "speaker": "M3.4 7.8H6L10 4.4V15.6L6 12.2H3.4Z M12.8 7.6C14 9 14 11 12.8 12.4 M15 5.6C17.2 8 17.2 12 15 14.4",
    "muted": "M3.4 7.8H6L10 4.4V15.6L6 12.2H3.4Z M13 8L17 12 M17 8L13 12",
    "shield": "M10 2.6L16.2 4.8V9.6C16.2 13.2 13.8 16 10 17.6C6.2 16 3.8 13.2 3.8 9.6V4.8Z",
    "gear": "M7.4 10A2.6 2.6 0 1 0 12.6 10A2.6 2.6 0 1 0 7.4 10Z M4.4 10A5.6 5.6 0 1 0 15.6 10A5.6 5.6 0 1 0 4.4 10Z M10 2.2V4.4 M10 15.6V17.8 M2.2 10H4.4 M15.6 10H17.8 M4.5 4.5L6 6 M14 14L15.5 15.5 M15.5 4.5L14 6 M6 14L4.5 15.5",
    "sliders": "M3 6.4H9.6 M14 6.4H17 M3 13.6H6 M10.4 13.6H17 M9.6 6.4A2.2 2.2 0 1 0 14 6.4A2.2 2.2 0 1 0 9.6 6.4Z M6 13.6A2.2 2.2 0 1 0 10.4 13.6A2.2 2.2 0 1 0 6 13.6Z",
    "hand": "M5 9.4H15A1.4 1.4 0 0 1 16.4 10.8V15.8A1.4 1.4 0 0 1 15 17.2H5A1.4 1.4 0 0 1 3.6 15.8V10.8A1.4 1.4 0 0 1 5 9.4Z M6.4 9.4V6.4A3.6 3.6 0 0 1 13.6 6.4V9.4",
    "pin": "M7.2 2.8H12.8 M8 2.8V8L5.4 11.4H14.6L12 8V2.8 M10 11.4V17.2",
    "folder": "M2.8 6A1.6 1.6 0 0 1 4.4 4.4H7.6L9.4 6.2H15.6A1.6 1.6 0 0 1 17.2 7.8V14A1.6 1.6 0 0 1 15.6 15.6H4.4A1.6 1.6 0 0 1 2.8 14Z",
    "pip": "M16.8 8.4V5.8A1.8 1.8 0 0 0 15 4H5A1.8 1.8 0 0 0 3.2 5.8V13A1.8 1.8 0 0 0 5 14.8H7.6 M11.2 11H16A1 1 0 0 1 17 12V15.2A1 1 0 0 1 16 16.2H11.2A1 1 0 0 1 10.2 15.2V12A1 1 0 0 1 11.2 11Z",
    "key": "M3.2 13.2A3.7 3.7 0 1 0 10.6 13.2A3.7 3.7 0 1 0 3.2 13.2Z M9.6 10.6L16.6 3.6 M13.4 6.8L15.8 9.2",
    "copy": "M8.4 6.8H15A1.6 1.6 0 0 1 16.6 8.4V15A1.6 1.6 0 0 1 15 16.6H8.4A1.6 1.6 0 0 1 6.8 15V8.4A1.6 1.6 0 0 1 8.4 6.8Z M4.4 13A1.6 1.6 0 0 1 3.4 11.6V5A1.6 1.6 0 0 1 5 3.4H11.6A1.6 1.6 0 0 1 13 4.4",
    "play": "M6.6 4.2L15.4 10L6.6 15.8Z",
    "pause": "M7 4.4V15.6 M13 4.4V15.6",
    "next": "M5 4.8L12.6 10L5 15.2Z M15.4 4.8V15.2",
    "prev": "M15 4.8L7.4 10L15 15.2Z M4.6 4.8V15.2",
    "up": "M4 12.4L10 6.4L16 12.4",
    "down": "M4 7.6L10 13.6L16 7.6",
}


class Icon(Gtk.Widget):
    __gtype_name__ = "MeridianIcon"

    def __init__(self, name, size=18, weight=1.6):
        super().__init__(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.size, self.weight = size, weight
        self.progress = None         # 0..1 draws a ring over a round icon
        self.set_can_target(False)
        self.set_name_(name)

    def set_name_(self, name):
        self.path = Gsk.Path.parse(ICONS[name])
        self.queue_draw()

    def do_measure(self, orientation, for_size):
        return self.size, self.size, -1, -1

    def do_snapshot(self, snap):
        stroke = Gsk.Stroke.new(self.weight)
        stroke.set_line_cap(Gsk.LineCap.ROUND)
        stroke.set_line_join(Gsk.LineJoin.ROUND)
        snap.scale(self.size / 20, self.size / 20)
        color = self.get_color()
        if self.progress is not None:
            color.alpha *= .45
        snap.append_stroke(self.path, stroke, color)
        if self.progress:
            angle = 2 * math.pi * min(self.progress, .999)
            x, y = 10 + 7.2 * math.sin(angle), 10 - 7.2 * math.cos(angle)
            arc = f"M10 2.8A7.2 7.2 0 {int(angle > math.pi)} 1 {x:.3f} {y:.3f}"
            blue = Gdk.RGBA()
            blue.parse("#0a84ff")
            snap.append_stroke(Gsk.Path.parse(arc), stroke, blue)


class Clamp(Gtk.Widget):
    """Prefers `width` pixels but may shrink to its child's minimum."""
    __gtype_name__ = "MeridianClamp"

    def __init__(self, child, width):
        super().__init__()
        self.width, self.child = width, child
        child.set_parent(self)

    def do_measure(self, orientation, for_size):
        low, nat, _a, _b = self.child.measure(orientation, for_size)
        if orientation == Gtk.Orientation.HORIZONTAL:
            nat = max(low, self.width)
        return low, nat, -1, -1

    def do_size_allocate(self, width, height, baseline):
        self.child.allocate(width, height, baseline, None)

    def do_dispose(self):
        if self.child:
            self.child.unparent()
            self.child = None


class Backdrop(Gtk.Widget):
    """Continues the page underneath the sidebar, mirrored and blurred, so the
    sidebar floats over it. The page itself keeps its full, uncovered width."""
    __gtype_name__ = "MeridianBackdrop"
    BLUR = 26

    def __init__(self, chrome, content):
        super().__init__(css_classes=["backdrop"], overflow=Gtk.Overflow.HIDDEN)
        self.chrome = chrome
        self.live = Gtk.WidgetPaintable.new(content)
        self.live.connect("invalidate-contents", lambda *_: self.get_mapped() and self.queue_draw())
        self.live.connect("invalidate-size", lambda *_: self.queue_draw())

    def do_snapshot(self, snap):
        width, top = self.get_width(), self.chrome.get_height()
        cw, ch = self.live.get_intrinsic_width(), self.live.get_intrinsic_height()
        if not cw or not ch:
            return
        rect, spill = Graphene.Rect(), self.BLUR * 2
        # Clip after blurring, so nothing bleeds into the toolbar strip.
        snap.push_clip(rect.init(0, top, width, ch))
        snap.push_blur(self.BLUR)
        # The blur fades wherever there is nothing to sample, so the page is also
        # continued a little past the seam, and mirrored past the top and bottom.
        for across, reach in ((-1, width + spill), (1, spill)):
            for down, y, strip in ((1, top, (0, ch)), (-1, top, (0, spill)),
                                   (-1, top + 2 * ch, (ch - spill, spill))):
                snap.save()
                snap.translate(Graphene.Point().init(width, y))
                snap.scale(across, down)
                snap.push_clip(Graphene.Rect().init(0, strip[0], reach, strip[1]))
                self.live.snapshot(snap, cw, ch)
                snap.pop()
                snap.restore()
        snap.pop()
        snap.pop()


def box(*children, vertical=False, spacing=0, css=(), **kw):
    orient = Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL
    b = Gtk.Box(orientation=orient, spacing=spacing, css_classes=list(css), **kw)
    for c in children:
        b.append(c)
    return b


def label(text="", css=(), xalign=0.0, ellipsize=True, **kw):
    lb = Gtk.Label(label=text, css_classes=list(css), xalign=xalign, **kw)
    if ellipsize:
        lb.set_ellipsize(Pango.EllipsizeMode.END)
    return lb


def icon_button(icon, tip, callback=None, action=None, size=18, css=("tool",), weight=1.6):
    b = Gtk.Button(child=Icon(icon, size, weight), tooltip_text=tip,
                   css_classes=list(css), focus_on_click=False)
    b.update_property([Gtk.AccessibleProperty.LABEL], [tip])
    if action:
        b.set_action_name(action)
    if callback:
        b.connect("clicked", lambda *_: callback())
    return b


def clear(container):
    while child := container.get_first_child():
        container.remove(child)


_textures = {}


def favicon(store, url, size, title=""):
    """A site's saved icon, or a coloured tile with its first letter."""
    path = store.icon_path(url) if url else None
    if path and path.exists():
        key = (str(path), path.stat().st_mtime_ns)
        try:
            if key not in _textures:
                _textures[key] = Gdk.Texture.new_from_filename(str(path))
            tex = _textures[key]
            img = Gtk.Image.new_from_paintable(tex)
            # Upscaling a 16px icon to a big tile is ugly: inset it instead.
            big = size > 32
            img.set_pixel_size(min(size - 8, max(32, tex.get_width())) if big else size)
            img.set_size_request(size, size)
            img.set_css_classes(["site-tile", "plain"] if big else ["site-icon"])
            img.set_overflow(Gtk.Overflow.HIDDEN)
            img.set_halign(Gtk.Align.CENTER)
            img.set_valign(Gtk.Align.CENTER)
            return img
        except Exception:
            path.unlink(missing_ok=True)
    from .store import host_of
    name = host_of(url) or title or "?"
    hue = int(hashlib.md5(name.encode()).hexdigest(), 16) % 7
    lb = Gtk.Label(label=(title or name)[:1].upper(), halign=Gtk.Align.CENTER,
                   valign=Gtk.Align.CENTER)
    lb.set_size_request(size, size)
    lb.set_css_classes(["site-tile" if size > 32 else "site-letter", f"hue{hue}"])
    return lb


class TrafficLights(Gtk.Box):
    __gtype_name__ = "MeridianTrafficLights"

    def __init__(self, win):
        super().__init__(spacing=9, css_classes=["lights"], valign=Gtk.Align.CENTER)

        def zoom():
            win.unmaximize() if win.is_maximized() else win.maximize()
        for css, icon, tip, fn in (
                ("red", "close", "Close window", win.close),
                ("yellow", "minus", "Minimize", win.minimize),
                ("green", "zoom", "Zoom", zoom)):
            self.append(icon_button(icon, tip, fn, size=9, weight=2.8, css=("light", css)))


ICONS["minus"] = "M3.6 10H16.4"
ICONS["zoom"] = "M4.5 8.5V15.5H11.5 M8.5 4.5H15.5V11.5"
