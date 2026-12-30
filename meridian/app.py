"""Application object: shared WebKit state, windows, settings, shortcuts."""
import gc
import weakref
from pathlib import Path

from gi.repository import Gdk, Gio, GLib, Gtk, WebKit

from . import APP_ID, APP_NAME, crashlog, gopass, media, pages, sleep
from .extension_ui import ExtensionUI
from .extensions import ExtensionHost
from .store import CACHE, DATA, ENGINES, Store
from .tab import Download
from .widgets import Icon, box, label
from .window import Window

SHORTCUTS = {
    "app.new-window": ["<Ctrl>n"], "app.new-private": ["<Ctrl><Shift>n"], "app.quit": ["<Ctrl>q"],
    "app.settings": ["<Ctrl>comma"],
    "win.new-tab": ["<Ctrl>t"], "win.close-tab": ["<Ctrl>w"], "win.reopen-tab": ["<Ctrl><Shift>t"],
    "win.next-tab": ["<Ctrl>Tab", "<Ctrl>Page_Down"],
    "win.prev-tab": ["<Ctrl><Shift>Tab", "<Ctrl><Shift>ISO_Left_Tab", "<Ctrl>Page_Up"],
    "win.location": ["<Ctrl>l", "F6"],
    "win.back": ["<Alt>Left", "<Ctrl>bracketleft"], "win.forward": ["<Alt>Right", "<Ctrl>bracketright"],
    "win.reload": ["<Ctrl>r", "F5"], "win.hard-reload": ["<Ctrl><Shift>r"],
    "win.find": ["<Ctrl>f"], "win.find-next": ["<Ctrl>g"], "win.find-prev": ["<Ctrl><Shift>g"],
    "win.zoom-in": ["<Ctrl>equal", "<Ctrl>plus", "<Ctrl>KP_Add"],
    "win.zoom-out": ["<Ctrl>minus", "<Ctrl>KP_Subtract"], "win.zoom-reset": ["<Ctrl>0"],
    "win.reader": ["<Ctrl><Alt>r"], "win.sidebar": ["<Ctrl><Shift>l"],
    "win.overview": ["<Ctrl><Shift>backslash", "<Ctrl><Shift>bar"],
    "win.history": ["<Ctrl>y", "<Ctrl>h"], "win.bookmarks": ["<Ctrl><Shift>b"],
    "win.downloads": ["<Ctrl>j"], "win.add-bookmark": ["<Ctrl>d"], "win.add-reading": ["<Ctrl><Shift>d"],
    "win.print": ["<Ctrl>p"], "win.save-page": ["<Ctrl>s"], "win.inspect": ["<Ctrl><Shift>i", "F12"],
    "win.fullscreen": ["F11"], "win.pip": ["<Ctrl><Shift>bracketright", "<Ctrl><Shift>braceright"],
    "win.logins": ["<Ctrl><Shift>k"],
    **{f"win.tab-number({n})": [f"<Ctrl>{n}"] for n in range(1, 10)},
}


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.add_main_option("private", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open a private window", None)
        self.windows, self.downloads = [], []
        self.settings_window = self._private = None
        self.quitting = self._extensions_on = False
        self._started = False

    # -- startup --------------------------------------------------------------
    def do_startup(self):
        Gtk.Application.do_startup(self)
        GLib.set_application_name(APP_NAME)
        Gtk.Window.set_default_icon_name(APP_ID)
        self.store = Store()
        crashlog.start(CACHE)
        # With no desktop portal GTK reports a DPI of -1, which WebKit turns into
        # a NaN zoom level and blank pages.
        gtk = Gtk.Settings.get_default()
        if gtk.get_property("gtk-xft-dpi") <= 0:
            gtk.set_property("gtk-xft-dpi", 96 * 1024)

        css = Gtk.CssProvider()
        css.load_from_path(str(Path(__file__).with_name("style.css")))
        # Above the user's own gtk.css, which would otherwise restyle the chrome.
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_USER + 10)

        self.desktop = None
        source = Gio.SettingsSchemaSource.get_default()
        if source and (schema := source.lookup("org.gnome.desktop.interface", True)):
            if schema.has_key("color-scheme"):
                self.desktop = Gio.Settings.new("org.gnome.desktop.interface")
                self.desktop.connect("changed::color-scheme", lambda *_: self.apply_prefs())

        self.session = WebKit.NetworkSession.new(str(DATA / "web"), str(CACHE / "web"))
        self.session.get_cookie_manager().set_persistent_storage(
            str(DATA / "web" / "cookies.db"), WebKit.CookiePersistentStorage.SQLITE)
        self._prepare(self.session)
        self.managers = weakref.WeakSet()
        self.settings = WebKit.Settings(
            enable_developer_extras=True, enable_smooth_scrolling=True,
            enable_back_forward_navigation_gestures=True, enable_media_stream=True,
            enable_webrtc=True, enable_encrypted_media=True, enable_site_specific_quirks=True,
            media_playback_requires_user_gesture=True,
            javascript_can_open_windows_automatically=False)
        # By default WebKit animates at the divisor of the refresh rate nearest 60fps,
        # so scrolling on a 240Hz screen only moves every fourth frame.
        features = WebKit.Settings.get_all_features()
        for i in range(features.get_length()):
            if features.get(i).get_identifier() == "PreferPageRenderingUpdatesNear60FPS":
                self.settings.set_feature_enabled(features.get(i), False)
        self.filter = None
        self._filter_on = False
        filters = WebKit.UserContentFilterStore.new(str(CACHE / "filters"))
        filters.save("trackers", GLib.Bytes.new(pages.block_rules()), None, self._filter_ready)
        # Python may otherwise clean up on whichever thread is running, and WebKit's
        # objects must only be released on this one.
        gc.disable()
        GLib.timeout_add_seconds(60, lambda: gc.collect() is not None)
        GLib.timeout_add_seconds(60, lambda: crashlog.trim() is None)
        GLib.timeout_add_seconds(60, lambda: sleep.sweep(self) is None)
        self.extensions = ExtensionHost(self)
        self.extension_ui = ExtensionUI(self)
        self.apply_prefs()
        self.store.listeners.append(self.apply_prefs)

        for name, fn in (("new-window", lambda: self.new_window()),
                         ("new-private", lambda: self.new_window(private=True)),
                         ("settings", lambda: self.show_settings()), ("quit", self.leave)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _v, fn=fn: fn())
            self.add_action(a)
        for action, keys in SHORTCUTS.items():
            self.set_accels_for_action(action, keys)

    def _prepare(self, session):
        session.get_website_data_manager().set_favicons_enabled(True)
        session.set_itp_enabled(self.store.pref("prevent_tracking"))
        session.connect("download-started", self._download)

    def content_manager(self):
        """Scripts and tracker blocking for one new tab."""
        m = WebKit.UserContentManager()
        media.install(m)
        if self._filter_on:
            m.add_filter(self.filter)
        self.managers.add(m)
        return m

    def private_session(self):
        """All open private windows share one in-memory session."""
        if not self._private:
            self._private = WebKit.NetworkSession.new_ephemeral()
            self._prepare(self._private)
        return self._private

    def _filter_ready(self, store, res):
        try:
            self.filter = store.save_finish(res)
        except GLib.Error as e:
            print("Tracker blocking is unavailable:", e.message)
        self.apply_prefs()

    def is_dark(self):
        mode = self.store.pref("appearance")
        if mode != "auto":
            return mode == "dark"
        return bool(self.desktop and self.desktop.get_string("color-scheme") == "prefer-dark")

    def apply_prefs(self):
        self.settings.set_enable_smooth_scrolling(self.store.pref("smooth_scrolling"))
        # Web pages follow this for prefers-color-scheme.
        dark, gtk = self.is_dark(), Gtk.Settings.get_default()
        # A system theme named "…-dark" would force dark pages even in light mode.
        gtk.set_property("gtk-theme-name", "Default")
        gtk.set_property("gtk-application-prefer-dark-theme", dark)
        if gtk.find_property("gtk-interface-color-scheme"):
            gtk.set_property("gtk-interface-color-scheme", Gtk.InterfaceColorScheme.DARK if dark
                             else Gtk.InterfaceColorScheme.LIGHT)
        self.settings.set_enable_javascript(self.store.pref("javascript"))
        for s in (self.session, self._private):
            if s:
                s.set_itp_enabled(self.store.pref("prevent_tracking"))
        want = bool(self.filter) and self.store.pref("block_trackers")
        if want != self._filter_on:
            self._filter_on = want
            for m in list(self.managers):
                m.add_filter(self.filter) if want else m.remove_filter(self.filter)
        for w in self.windows:
            w.apply_theme()

    def do_handle_local_options(self, options):
        if options.contains("private"):
            self.register(None)
            self.activate_action("new-private", None)
            # A second launch only forwards the request to the running app.
            return 0 if self.get_is_remote() else -1
        return -1

    # -- windows and session ----------------------------------------------------
    def do_activate(self):
        if self.windows:
            if not self._just_private():
                self.new_window()
            return
        saved = self.store.data["session"] if self.store.pref("restore_session") else []
        for entry in saved:
            if entry.get("tabs"):
                self.new_window(restore=entry)
        if not self.windows:
            self.new_window()
        self._started = True

    def _start_extensions(self):
        if not self._extensions_on:
            self._extensions_on = True
            GLib.idle_add(lambda: self.extensions.start() and False)

    def _just_private(self):
        """True once, when --private already opened this launch's window."""
        first, self._started = not self._started, True
        return first and self.windows[0].is_private

    def do_open(self, files, _n, _hint):
        uris = [f.get_uri() for f in files]
        win = next((w for w in self.windows if w.is_active() and not w.is_private), None) or next(
            (w for w in self.windows if not w.is_private), None)
        if not win:
            self.new_window(uris=uris)
            return
        for u in uris:
            win.new_tab(u)
        win.present()

    def new_window(self, private=False, uris=(), restore=None, tab=None):
        if not private:
            self._start_extensions()
        win = Window(self, private)
        self.windows.append(win)
        if tab:
            win.take(tab)
        elif restore:
            for t in restore["tabs"]:
                pin = t.get("pin")
                if t.get("pinned") and t["url"]:      # saved by an older version
                    pin = t["url"]
                    self.store.add("pins", pin, t.get("title"))
                win.new_tab(t["url"] or None, title=t.get("title", ""), pin=pin, select=False, lazy=True)
            win.select(win.tabs[min(restore.get("active", 0), len(win.tabs) - 1)])
        else:
            for u in uris:
                win.new_tab(u)
            if not uris:
                win.new_tab()
        win.present()
        return win

    def save_session(self):
        if self.quitting:
            return
        self.store.data["session"] = [
            {"active": w.tabs.index(w.active) if w.active in w.tabs else 0,
             "tabs": [{"url": t.address, "title": t.title, "pin": t.pin} for t in w.tabs]}
            for w in self.windows if not w.is_private and any(t.address for t in w.tabs)]
        self.store.save_soon()

    def window_closing(self, win):
        # Closing the last ordinary window keeps its tabs for next time.
        last = not win.is_private and not any(w is not win and not w.is_private for w in self.windows)
        if last:
            self.save_session()
        self.windows.remove(win)
        if not last:
            self.save_session()
        if win.is_private and not any(w.is_private for w in self.windows):
            self._private = None
        if not self.windows and self.settings_window:
            self.settings_window.close()
        self.store.save()

    def leave(self):
        self.save_session()
        self.quitting = True
        for x in self.extensions.enabled():
            x.save_now()
        self.store.save()
        self.quit()

    def _download(self, session, item):
        self.downloads.append(Download(self, session, item))
        for w in self.windows:
            w.fill_downloads()
        active = self.get_active_window()
        if isinstance(active, Window):
            active.show_downloads(briefly=True)

    def downloads_changed(self, _download=None):
        for w in self.windows:
            w.fill_downloads()

    def clear_downloads(self):
        self.downloads = [d for d in self.downloads if d.state == "active"]
        for w in self.windows:
            w.fill_downloads()

    # -- settings -----------------------------------------------------------------
    def switch_row(self, text, key):
        sw = Gtk.Switch(active=self.store.pref(key), valign=Gtk.Align.CENTER)
        sw.connect("notify::active", lambda s, _p: self.store.set_pref(key, s.get_active()))
        # The same setting can be shown in several windows.
        listener = lambda: sw.set_active(self.store.pref(key))
        sw.connect("realize", lambda *_: self.store.listeners.append(listener))
        sw.connect("unrealize", lambda *_: self.store.listeners.remove(listener))
        name = label(text, hexpand=True)
        sw.update_property([Gtk.AccessibleProperty.LABEL], [text])
        return box(name, sw, spacing=16, css=("setting",))

    def _choice_row(self, text, key, options):
        values = list(options)
        dd = Gtk.DropDown.new_from_strings([options[v] for v in values])
        dd.set_valign(Gtk.Align.CENTER)
        dd.set_selected(values.index(self.store.pref(key)) if self.store.pref(key) in values else 0)
        dd.connect("notify::selected", lambda d, _p: self.store.set_pref(key, values[d.get_selected()]))
        return box(label(text, hexpand=True), dd, spacing=16, css=("setting",))

    def show_settings(self, pane="General"):
        if self.settings_window:
            self.settings_window.show_pane(pane)
            self.settings_window.present()
            return
        win = Gtk.Window(application=self, title="Settings", default_width=560, resizable=False,
                         transient_for=self.get_active_window())
        self.settings_window = win

        def closed(*_):
            self.settings_window = None
            self.store.listeners.remove(theme)
            return False

        def theme():
            win.set_css_classes(["meridian", "sheet", "dark" if self.is_dark() else "light"]
                                + ([] if self.store.pref("own_frame") else ["plain-frame"]))
        stack = Gtk.Stack(vhomogeneous=False, margin_start=22, margin_end=22, margin_bottom=24)
        nav = box(spacing=4, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=14)
        wipe = Gtk.Button(label="Clear…", css_classes=["text"], valign=Gtk.Align.CENTER)
        wipe.connect("clicked", lambda *_: self.confirm_clear(win))
        panes = {
            "General": ("gear", [
                self._choice_row("Appearance", "appearance",
                                 {"auto": "Match system", "light": "Light", "dark": "Dark"}),
                self.switch_row("Reopen tabs from last session", "restore_session"),
                self.switch_row("Free memory from tabs unused for 15 minutes", "sleep_tabs"),
                self.switch_row("Smooth scrolling (applies to new tabs)", "smooth_scrolling"),
                self.switch_row("Draw rounded corners and shadow", "own_frame")]),
            "Toolbar": ("sliders", [
                self.switch_row("Tint toolbar with website color", "tint_toolbar")]),
            "Search": ("search", [
                self._choice_row("Search engine", "engine", {e: e for e in ENGINES})]),
            "Privacy": ("hand", [
                self.switch_row("Prevent cross-site tracking", "prevent_tracking"),
                self.switch_row("Block known trackers", "block_trackers"),
                self.switch_row("Allow JavaScript", "javascript"),
                *([self.switch_row("Fill logins from gopass", "gopass")] if gopass.installed() else []),
                box(label("History and website data", hexpand=True), wipe, spacing=16, css=("setting",))]),
        }
        panes["Extensions"] = ("puzzle", self.extension_ui.settings_pane(win))
        buttons = {}

        def show(name):
            stack.set_visible_child_name(name)
            for n, b in buttons.items():
                (b.add_css_class if n == name else b.remove_css_class)("active")
        for name, (icon, rows) in panes.items():
            b = Gtk.Button(css_classes=["pane"], child=box(
                Icon(icon, 22, 1.4), label(name, xalign=0.5, ellipsize=False), vertical=True, spacing=4))
            b.connect("clicked", lambda _b, n=name: show(n))
            buttons[name] = b
            nav.append(b)
            stack.add_named(box(*rows, vertical=True, css=("group",)) if isinstance(rows, list) else rows, name)
        from .widgets import icon_button
        close = box(icon_button("close", "Close settings", win.close, size=9, weight=2.8, css=("light", "red")),
                    css=("lights",), margin_top=14, margin_start=8, valign=Gtk.Align.START, halign=Gtk.Align.START)
        head = Gtk.Overlay(child=nav)
        head.add_overlay(close)
        win.set_titlebar(Gtk.Box(visible=False))
        win.set_child(box(Gtk.WindowHandle(child=head), stack, vertical=True))
        keys = Gtk.ShortcutController()
        for k in ("Escape", "<Ctrl>w"):
            keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(k),
                                               Gtk.CallbackAction.new(lambda *_: win.close() or True)))
        win.add_controller(keys)
        theme()
        self.store.listeners.append(theme)
        win.connect("close-request", closed)
        win.show_pane = show
        show(pane)
        win.present()

    def confirm_clear(self, parent):
        def done(dlg, res):
            try:
                if dlg.choose_finish(res) != 1:
                    return
            except GLib.Error:
                return
            self.session.get_website_data_manager().clear(WebKit.WebsiteDataTypes.ALL, 0, None, None)
            for w in self.windows:
                w.closed_tabs.clear()
            self.store.clear_history()
        Gtk.AlertDialog(message="Clear history and website data?",
                        detail="This removes your browsing history, cookies and caches, and signs you out "
                               "of websites. Bookmarks are kept.",
                        buttons=["Cancel", "Clear"], cancel_button=0, default_button=0).choose(parent, None, done)


def main(argv):
    # Bare words such as "example.com" would otherwise be opened as local files.
    args = [argv[0]]
    for a in argv[1:]:
        if not a.startswith("-") and "://" not in a and not Path(a).exists() and "." in a:
            a = "https://" + a
        args.append(a)
    return App().run(args)
