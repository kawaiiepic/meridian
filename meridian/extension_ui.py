"""Extensions in the interface: toolbar buttons, popups, installing, settings."""
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, WebKit

from . import APP_NAME
from .extensions import ApiError
from .widgets import Icon, box, clear, icon_button, label

STORE = "https://addons.mozilla.org/firefox/extensions/"
IN_TOOLBAR = 4


def picture(x, tab, size):
    tex = x.icon(tab, size * 2)
    if not tex:
        return Icon("puzzle", size)
    img = Gtk.Image.new_from_paintable(tex)
    img.set_pixel_size(size)
    return img


def badge_colour(c):
    if isinstance(c, list) and len(c) >= 3 and any(c):
        return "rgb({},{},{})".format(*(int(v) for v in c[:3]))
    if isinstance(c, str):
        rgba = Gdk.RGBA()
        if rgba.parse(c) and rgba.alpha:
            return rgba.to_string()
    return None


class Exact(Gtk.Widget):
    """Holds its child at exactly one size; a web view never asks to shrink."""
    __gtype_name__ = "MeridianExact"

    def __init__(self, child, width, height):
        super().__init__(overflow=Gtk.Overflow.HIDDEN, css_classes=["extframe"])
        self.child, self.size = child, (width, height)
        child.set_parent(self)

    def set_size(self, width, height):
        self.size = width, height
        self.queue_resize()

    def do_measure(self, orientation, _for_size):
        n = self.size[orientation == Gtk.Orientation.VERTICAL]
        self.child.measure(orientation, -1)
        return n, n, -1, -1

    def do_size_allocate(self, width, height, baseline):
        self.child.allocate(width, height, baseline, None)

    def do_dispose(self):
        if self.child:
            self.child.unparent()
            self.child = None
        Gtk.Widget.do_dispose(self)


class Popup(Gtk.Popover):
    """An extension's own little page, hanging from its button."""
    __gtype_name__ = "MeridianExtensionPopup"

    def __init__(self, host, x, uri):
        super().__init__(has_arrow=False, css_classes=["extpopup"])
        self.host, self.x = host, x
        self.view = host.make_view(x, popup=True)
        self.view.connect("close", lambda *_: self.popdown())
        self.frame = Exact(self.view, 320, 200)
        self.set_child(self.frame)
        self.view.load_uri(uri)
        self.connect("closed", self._closed)

    def resize(self, width, height):
        self.frame.set_size(max(width, 25), max(height, 25))
        self.present()

    def _closed(self, *_):
        host, view = self.host, self.view
        if host.popover is self:
            host.popover = None
        host.popup_shown(self.x, False)

        def finish():
            for x in host.all:
                for c in [c for c in x.contexts.values() if c.view is view]:
                    c.close()
            view.terminate_web_process()
            if self.get_parent():
                self.unparent()
            return False
        GLib.idle_add(finish)


class ExtensionBar:
    """Mixed into Window."""
    def _extension_bar(self):
        self.ext_box = box()
        self.puzzle = icon_button("puzzle", "Extensions", self._extension_menu)
        self.add_ext = Gtk.Button(label=f"Add to {APP_NAME}", css_classes=["pill"], visible=False,
                                  valign=Gtk.Align.CENTER)
        self.add_ext.connect("clicked", lambda *_: self._add_clicked())
        return box(self.ext_box, self.puzzle, visible=not self.is_private)

    def fill_extensions(self):
        if self.is_private or not self.active:
            return
        host, tab = self.app.extensions, self.active
        shown = [x for x in host.enabled() if x.action is not None][:IN_TOOLBAR]
        # Rebuilding a button would close the popup hanging from it.
        have = getattr(self, "_ext_buttons", {})
        if list(have) != [x.key for x in shown]:
            clear(self.ext_box)
            have = self._ext_buttons = {}
            for x in shown:
                b = Gtk.Button(css_classes=["tool"], focus_on_click=False, child=Gtk.Overlay())
                b.connect("clicked", lambda b, k=x.key: host.click(host.by_key(k), self, b))
                b.badge = label(css=("badge",), halign=Gtk.Align.END, valign=Gtk.Align.END, ellipsize=False)
                b.badge.set_can_target(False)
                b.get_child().add_overlay(b.badge)
                b.style = Gtk.CssProvider()
                b.badge.get_style_context().add_provider(b.style, Gtk.STYLE_PROVIDER_PRIORITY_USER + 30)
                self.ext_box.append(b)
                have[x.key] = b
        for x in shown:
            b = have[x.key]
            b.get_child().set_child(box(picture(x, tab, 18), halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER))
            text = str(x.prop("badge", tab, "") or "")
            b.badge.set_label(text[:5])
            b.badge.set_visible(bool(text))
            colour = badge_colour(x.prop("color", tab))
            b.style.load_from_string(f"label {{ background: {colour}; }}" if colour else "")
            b.set_tooltip_text(x.title(tab))
            b.update_property([Gtk.AccessibleProperty.LABEL], [x.title(tab)])
            b.set_sensitive(x.prop("enabled", tab, True))
        self.sync_add()

    def sync_add(self):
        """The button for the add-on whose store page is open: add it, or say that it is here."""
        host, ui = self.app.extensions, self.app.extension_ui
        slug = not self.is_private and self.active and host.store_slug(self.active.address)
        have = host.from_store(slug) if slug else None
        on = have and have.entry["enabled"]
        text = f"Add to {APP_NAME}" if not have else "✓ Added" if on else "Turn On"
        self.add_ext.set_label(text)
        self.add_ext.set_css_classes(["pill", "quiet"] if on else ["pill"])
        self.add_ext.set_tooltip_text(f"Manage {have.name}" if on else f"{have.name} is switched off" if have else "")
        self.add_ext.set_visible(bool(slug) and not ui.busy)

    def _add_clicked(self):
        host = self.app.extensions
        have = host.from_store(host.store_slug(self.active.address))
        if not have:
            self.app.extension_ui.add_from_store(self)
        elif have.entry["enabled"]:
            self.app.show_settings("Extensions")
        else:
            host.set_enabled(have, True)

    def _extension_menu(self):
        host, tab = self.app.extensions, self.active
        pop = Gtk.Popover(has_arrow=False, css_classes=["extmenu"])
        pop.set_parent(self.puzzle)
        pop.connect("closed", lambda *_: GLib.idle_add(lambda: pop.unparent() and False))
        rows = box(vertical=True)

        def row(icon, text, fn, extra=None):
            def go(*_):
                pop.popdown()
                GLib.idle_add(lambda: fn() and False)
            b = Gtk.Button(child=box(icon, label(text, hexpand=True), spacing=10), css_classes=["row"], hexpand=True)
            b.connect("clicked", go)
            rows.append(box(b, *([extra] if extra else []), spacing=2))
        for x in host.enabled():
            gear = None
            if host.options(x):
                gear = icon_button("gear", f"{x.name} settings", lambda x=x: (pop.popdown(), host.open_options(x)), size=15)
            usable = x.action is not None
            row(picture(x, tab, 18), x.name, lambda x=x, u=usable: host.click(x, self) if u else self.app.show_settings("Extensions"), gear)
        if host.enabled():
            rows.append(Gtk.Separator())
        slug = host.store_slug(tab.address)
        if slug and not host.from_store(slug):
            row(Icon("plus", 18), f"Add This Extension to {APP_NAME}", lambda: self.app.extension_ui.add_from_store(self))
        row(Icon("search", 18), "Get Extensions…", lambda: self.new_tab(STORE))
        row(Icon("gear", 18), "Manage Extensions…", lambda: self.app.show_settings("Extensions"))
        pop.set_child(rows)
        pop.popup()

    def show_extension_popup(self, x, uri, button=None):
        host = self.app.extensions
        if host.popover:
            host.popover.popdown()
        pop = host.popover = Popup(host, x, uri)
        pop.set_parent(button or getattr(self, "_ext_buttons", {}).get(x.key) or self.puzzle)
        pop.popup()


class ExtensionUI:
    """Dialogs and the settings pane."""
    def __init__(self, app):
        self.app, self.host, self.busy, self.pane = app, app.extensions, False, None

    def _error(self, parent, text):
        Gtk.AlertDialog(message="The extension could not be added", detail=text, buttons=["OK"]).show(parent)

    def add_from_store(self, win):
        slug = self.host.store_slug(win.active.address)
        if not slug or self.busy:
            return
        self.busy = True
        win.fill_extensions()
        win.toast("Downloading extension…")

        def done(prepared, error):
            self.busy = False
            win.fill_extensions()
            self._error(win, error) if error else self.ask(win, prepared)
        self.host.fetch(slug, done)

    def add_file(self, parent, path):
        try:
            self.ask(parent, self.host.prepare(path))
        except ApiError as e:
            self._error(parent, str(e))

    def downloaded(self, path):
        """Offer to add an extension that was just downloaded."""
        win = self.app.get_active_window()
        if path.lower().endswith(".xpi") and win in self.app.windows and not win.is_private:
            self.add_file(win, path)

    def pick(self, parent):
        def picked(dlg, res):
            try:
                self.add_file(parent, dlg.open_finish(res).get_path())
            except GLib.Error:
                pass
        kinds = Gtk.FileFilter(name="Firefox extensions (.xpi)")
        kinds.add_suffix("xpi")
        Gtk.FileDialog(title="Choose an Extension", default_filter=kinds).open(parent, None, picked)

    def ask(self, parent, prepared):
        name, version, can, missing = self.host.describe(prepared)
        old = self.host.existing(prepared)
        text = "It will be able to:\n" + "\n".join("•  " + c for c in can) if can else "It asks for no special access."
        if missing:
            text += f"\n\nParts of it may not work, because {APP_NAME} does not support " + (
                ", ".join(missing[:-1]) + " or " + missing[-1] if len(missing) > 1 else missing[0]) + "."

        def answered(dlg, res):
            try:
                ok = dlg.choose_finish(res) == 1
            except GLib.Error:
                ok = False
            if not ok:
                self.host.discard(prepared)
                return
            try:
                x = self.host.install(prepared)
            except (ApiError, OSError, ValueError, TypeError, AttributeError) as e:
                self.host.discard(prepared)
                self._error(parent, str(e))
                return
            win = parent if parent in self.app.windows else next(iter(self.app.windows), None)
            if win:
                win.toast(f"{x.name} {'updated' if old else 'added'}.")
        Gtk.AlertDialog(message=f"Update “{name}” from {old.version} to {version}?" if old else f"Add “{name}”?", detail=text,
                        buttons=["Cancel", "Update" if old else "Add"], cancel_button=0, default_button=1).choose(parent, None, answered)

    def settings_pane(self, win):
        """Rows for the settings window, kept current while it is open."""
        rows = box(vertical=True, css=("group",))
        scroll = Gtk.ScrolledWindow(child=rows, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_height=True, max_content_height=380)

        def text(name, css, fn):
            b = Gtk.Button(label=name, css_classes=["text", *css], valign=Gtk.Align.CENTER)
            b.connect("clicked", lambda *_: fn())
            return b

        def get():
            w = next((w for w in self.app.windows if not w.is_private), None) or self.app.new_window()
            win.close()
            w.new_tab(STORE)
            w.present()

        def remove(x):
            def done(dlg, res):
                try:
                    if dlg.choose_finish(res) == 1:
                        self.host.remove(x)
                        fill()
                except GLib.Error:
                    pass
            Gtk.AlertDialog(message=f"Remove “{x.name}”?", detail="Its settings and data will be deleted too.",
                            buttons=["Cancel", "Remove"], cancel_button=0, default_button=0).choose(win, None, done)

        def review(x):
            def done(prepared, error):
                if error:
                    self._error(win, error)
                elif prepared:
                    self.ask(win, prepared)
            self.host.fetch(x.entry["origin"], done)

        def check():
            def done(n, error):
                state.set_label(f"Could not check. {error}" if error else "Everything is up to date." if not n
                                else f"{n} update{'s' if n > 1 else ''} found.")
            state.set_label("Checking…")
            self.host.check_updates(done)

        def fill():
            clear(rows)
            for x in self.host.all:
                sw = Gtk.Switch(active=x.entry["enabled"], valign=Gtk.Align.CENTER)
                sw.update_property([Gtk.AccessibleProperty.LABEL], [x.name])
                sw.connect("notify::active", lambda s, _p, x=x: GLib.idle_add(
                    lambda on=s.get_active(): (self.host.set_enabled(x, on), fill()) and False))
                detail = label(f"{x.version}  {x.manifest.get('description') or ''}".strip(), css=("dim", "small"))
                extra, ready = [], self.host.waiting(x)
                if x.entry.get("needs_ok"):
                    detail.set_label(f"Version {x.entry['needs_ok']} wants more access")
                    extra.append(text("Review…", (), lambda x=x: review(x)))
                elif ready:
                    detail.set_label(f"{ready} is ready; close its page to switch")
                    extra.append(text("Use Now", (), lambda x=x: self.host.update_now(x)))
                if x.entry["enabled"] and self.host.options(x):
                    extra.append(icon_button("gear", f"{x.name} settings", lambda x=x: (win.close(), self.host.open_options(x)), size=16))
                extra.append(icon_button("trash", f"Remove {x.name}", lambda x=x: remove(x), size=16))
                rows.append(box(box(picture(x, None, 28), valign=Gtk.Align.CENTER),
                                box(label(x.name), detail, vertical=True, hexpand=True, valign=Gtk.Align.CENTER),
                                *extra, sw, spacing=8, css=("setting", "extension")))
            if not self.host.all:
                rows.append(box(label("No extensions yet", css=("dim",), hexpand=True), css=("setting",)))
        auto = box(self.app.switch_row("Update extensions automatically", "update_extensions"), vertical=True,
                   css=("group",), margin_top=12)
        state = label("New versions are checked for once a day.", css=("dim", "small"), hexpand=True)
        fill()
        self.pane = fill
        win.connect("close-request", lambda *_: setattr(self, "pane", None))
        note = label("Only Firefox extensions can be added. They stay off in private windows.", css=("dim", "small"), margin_top=10)
        return box(scroll, box(text("Get Extensions…", (), get), text("Add from File…", (), lambda: self.pick(win)), spacing=6, margin_top=12), auto,
                   box(state, text("Check Now", (), check), spacing=8, margin_top=8), note, vertical=True)

    def changed(self):
        if self.pane:
            self.pane()
