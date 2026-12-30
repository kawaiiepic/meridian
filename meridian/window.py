"""The browser window: toolbar, tab strip, sidebar, start page, overview."""
import time

from gi.repository import Gdk, Gio, GLib, Gtk, WebKit

from . import gopass, tabdrag
from .extension_ui import ExtensionBar
from .extensions import SCHEME as EXTENSION
from .media import MediaStack
from .store import host_of
from .tab import DownloadRow, Tab
from .widgets import (Backdrop, Clamp, Icon, TrafficLights, box, clear, favicon, icon_button, label)



def on_click(widget, fn, button=1):
    g = Gtk.GestureClick(button=button)
    g.connect("released", lambda _g, _n, x, y: fn())
    widget.add_controller(g)


def scroller(child, **kw):
    return Gtk.ScrolledWindow(child=child, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, **kw)


class Window(ExtensionBar, Gtk.ApplicationWindow):
    __gtype_name__ = "MeridianWindow"
    count = 0

    def __init__(self, app, private=False):
        super().__init__(application=app, default_width=1280, default_height=820)
        Window.count += 1
        self.app, self.store, self.is_private = app, app.store, private
        self.session = app.private_session() if private else app.session
        self.tabs, self.active, self.closed_tabs = [], None, []
        self.picked, self.choices = -1, []
        self.in_page_fullscreen = False
        self.side_page = "home"
        self.add_css_class("meridian")
        if private:
            self.add_css_class("private")
        # An invisible titlebar keeps GTK's shadows and resize edges while the
        # toolbar and sidebar draw all the way to the top.
        self.set_titlebar(Gtk.Box(visible=False))

        self.tint = Gtk.CssProvider()
        self.tint_class = f"tint{Window.count}"
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self.tint, Gtk.STYLE_PROVIDER_PRIORITY_USER + 20)

        self._actions()
        self._build()
        self.apply_theme()
        self.store.listeners.append(self.refresh)
        self.connect("close-request", self._on_close)
        for prop in ("maximized", "fullscreened"):
            self.connect(f"notify::{prop}", lambda *_: self._sync_lights())

    # ======================================================================
    # Construction
    # ======================================================================
    def _build(self):
        # Toolbar
        self.lights = TrafficLights(self)
        self.side_btn = box(icon_button("sidebar", "Show sidebar", action="win.sidebar"), css=("capsule",))
        self.back = icon_button("back", "Back", action="win.back", weight=1.9)
        self.fwd = icon_button("forward", "Forward", action="win.forward", weight=1.9)
        self._history_menus()
        left = box(self.lights, self.side_btn, box(self.back, self.fwd, css=("capsule",)), spacing=8)

        # Only needed while the sidebar, which has its own, is hidden.
        self.dl_btn = icon_button("download", "Downloads", self.toggle_downloads)
        self.share_btn = Gtk.MenuButton(child=Icon("share"), tooltip_text="Share", menu_model=self._share_menu())
        self.share_btn.get_first_child().add_css_class("tool")
        self.share_btn.get_popover().set_has_arrow(False)
        right = box(self._extension_bar(), self.dl_btn, self.share_btn, icon_button("plus", "New tab", action="win.new-tab"),
                    icon_button("tabs", "Tab overview", action="win.overview"), css=("capsule",))
        right = box(self.add_ext, right, spacing=8)

        bar = Gtk.CenterBox(css_classes=["toolbar"], start_widget=left,
                            center_widget=Clamp(self._address(), 620), end_widget=right)
        bar.set_shrink_center_last(False)
        self.toolbar = Gtk.WindowHandle(child=bar)

        self.chrome = box(self.toolbar, self._find_bar(), vertical=True,
                          css=("chrome", self.tint_class))

        # Content
        self.pages = Gtk.Stack(css_classes=["content"])
        self.start = box(vertical=True, spacing=30, margin_top=52, margin_bottom=60,
                         margin_start=32, margin_end=32)
        edit = Gtk.MenuButton(child=Icon("sliders"), tooltip_text="Customize start page",
                              halign=Gtk.Align.END, valign=Gtk.Align.END, css_classes=["edit"])
        edit.get_first_child().add_css_class("tool")
        edit.set_popover(self._start_options())
        wrap = box(edit, css=("capsule", "edit"), halign=Gtk.Align.END, valign=Gtk.Align.END)
        edit.remove_css_class("edit")
        start = Gtk.Overlay(child=scroller(box(Clamp(self.start, 800), halign=Gtk.Align.CENTER)),
                            css_classes=["start"])
        start.add_overlay(wrap)
        self.pages.add_named(start, "start")
        self.flow = Gtk.FlowBox(homogeneous=True, column_spacing=26, row_spacing=26, min_children_per_line=2,
                                max_children_per_line=5, selection_mode=Gtk.SelectionMode.NONE,
                                margin_top=30, margin_bottom=30, margin_start=36, margin_end=36,
                                valign=Gtk.Align.START)
        self.login_offer = gopass.Offer(self)
        self.body = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=140)
        self.body.add_named(self.pages, "pages")
        self.body.add_named(scroller(self.flow, css_classes=["overview"]), "overview")

        # Bubble phase, so a web page always gets Escape first.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._body_key)
        self.add_controller(keys)

        self.status = label(css=("panel", "small"), halign=Gtk.Align.START, valign=Gtk.Align.END,
                            visible=False, max_width_chars=90, margin_start=8, margin_bottom=8)
        self.status.set_can_target(False)
        self.toast_label = label(css=("panel", "toast"), halign=Gtk.Align.CENTER, valign=Gtk.Align.END,
                                 visible=False)
        content = Gtk.Overlay(child=self.body, vexpand=True)
        content.add_overlay(self.status)
        content.add_overlay(self.toast_label)

        self.suggest = box(vertical=True, css=("panel", "suggest"), halign=Gtk.Align.START,
                           valign=Gtk.Align.START, visible=False)
        main = box(self.chrome, content, vertical=True, hexpand=True)
        # Toolbar colour continues above, the page itself below.
        self.side_strip = box(css=("chrome", self.tint_class), vexpand=True)
        side = Gtk.Overlay(child=self.side_strip, css_classes=["sidebar"])
        side.add_overlay(Backdrop(self.chrome, content))
        panel = self._sidebar()
        side.add_overlay(panel)
        side.set_measure_overlay(panel, True)
        self.side = Gtk.Revealer(child=side, transition_type=Gtk.RevealerTransitionType.SLIDE_RIGHT,
                                 transition_duration=200, reveal_child=False, hexpand=False)
        self.side.connect("notify::child-revealed", lambda *_: self._sync_lights())
        root = Gtk.Overlay(child=box(self.side, main), css_classes=["shell"])
        root.set_overflow(Gtk.Overflow.HIDDEN)
        self.root_overlay = root
        root.add_overlay(self.suggest)
        root.add_overlay(self._downloads_panel())
        self.set_child(root)
        self.fill_downloads()
        if self.store.pref("sidebar_open"):
            self.side.set_transition_duration(0)
            self.side.set_reveal_child(True)
            self.side.set_transition_duration(200)
        self._sync_lights()

    def _address(self):
        self.page_btn = Gtk.MenuButton(child=Icon("page", 16), tooltip_text="Page menu")
        self.page_btn.get_first_child().add_css_class("tool")
        self._page_menu()
        self.reader_btn = icon_button("reader", "Show Reader", action="win.reader", size=16)
        self.shown = label("Search or enter website name", css=("shown", "placeholder"), xalign=0.5,
                           hexpand=True)
        self.shown_btn = Gtk.Button(child=self.shown, hexpand=True, focus_on_click=False,
                                    tooltip_text="Search or enter website name")
        self.shown_btn.connect("clicked", lambda *_: self.edit_address())
        self.entry = Gtk.Entry(placeholder_text="Search or enter website name", hexpand=True)
        self.entry.connect("changed", lambda *_: self._suggest())
        self.entry.connect("activate", lambda *_: self._go())
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._entry_key)
        self.entry.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: GLib.idle_add(self._entry_left))
        self.entry.add_controller(focus)
        self.addr_stack = Gtk.Stack(hexpand=True)
        self.addr_stack.add_named(self.shown_btn, "show")
        self.addr_stack.add_named(self.entry, "edit")
        self.pip_btn = icon_button("pip", "Picture in Picture", action="win.pip", size=16)
        self.pip_btn.set_visible(False)
        self.key_btn = Gtk.MenuButton(child=Icon("key", 16), tooltip_text="Logins from gopass", visible=False,
                                      popover=gopass.Logins(self))
        self.key_btn.get_first_child().add_css_class("tool")
        self.reload_btn = icon_button("reload", "Reload", action="win.reload-or-stop", size=16)
        self.progress = Gtk.ProgressBar(valign=Gtk.Align.END, visible=False)
        self.progress.set_can_target(False)
        self.addr = Gtk.Overlay(css_classes=["capsule", "address"], child=box(
            self.page_btn, self.reader_btn, self.addr_stack, self.pip_btn, self.key_btn, self.reload_btn))
        self.addr.add_overlay(self.progress)
        return self.addr

    def _find_bar(self):
        self.find_entry = Gtk.Entry(placeholder_text="Find on page", width_chars=24)
        self.find_entry.connect("changed", lambda *_: self._find())
        self.find_entry.connect("activate", lambda *_: self._find_step(1))
        keys = Gtk.EventControllerKey()

        def key(_c, val, _code, mods):
            if val == Gdk.KEY_Escape:
                self.close_find()
                return True
            if val in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and mods & Gdk.ModifierType.SHIFT_MASK:
                self._find_step(-1)
                return True
            return False
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", key)
        self.find_entry.add_controller(keys)
        self.find_info = label(css=("dim",), ellipsize=False)
        done = Gtk.Button(label="Done", css_classes=["text"])
        done.connect("clicked", lambda *_: self.close_find())
        self.findbar = box(
            self.find_info,
            box(icon_button("back", "Previous match", lambda: self._find_step(-1), size=14),
                icon_button("forward", "Next match", lambda: self._find_step(1), size=14), css=("capsule",)),
            box(Icon("search", 14), self.find_entry, css=("findfield",), spacing=4),
            done, spacing=8, css=("find",), halign=Gtk.Align.END, visible=False)
        return self.findbar

    # -- actions ------------------------------------------------------------
    def _actions(self):
        def act(name, fn, param=None):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(param) if param else None)
            a.connect("activate", lambda _a, v: fn(v.unpack()) if param else fn())
            self.add_action(a)
        act("new-tab", lambda: self.new_tab())
        act("close-tab", lambda: self.close_tab(self.active))
        act("reopen-tab", self.reopen)
        act("next-tab", lambda: self._cycle(1))
        act("prev-tab", lambda: self._cycle(-1))
        act("tab-number", self._tab_number, "i")
        act("location", self.edit_address)
        act("back", lambda: self._go_history(-1))
        act("forward", lambda: self._go_history(1))
        act("jump", self._jump, "i")
        act("reload", lambda: self.active.address and self.active.reload())
        act("hard-reload", lambda: self.active.address and self.active.reload(True))
        act("reload-or-stop", self._reload_or_stop)
        act("find", self.open_find)
        act("find-next", lambda: self._find_step(1))
        act("find-prev", lambda: self._find_step(-1))
        act("zoom-in", lambda: self._zoom(1))
        act("zoom-out", lambda: self._zoom(-1))
        act("zoom-reset", lambda: self._zoom(0))
        act("reader", lambda: self.active.toggle_reader())
        act("sidebar", self.toggle_sidebar)
        act("overview", self.toggle_overview)
        act("history", lambda: self.show_side("history"))
        act("bookmarks", lambda: self.show_side("bookmarks"))
        act("reading-list", lambda: self.show_side("reading"))
        act("add-bookmark", lambda: self._save_page("bookmarks", "Bookmark added"))
        act("add-favorite", lambda: self._save_page("favorites", "Added to Favorites"))
        act("add-reading", lambda: self._save_page("reading", "Added to Reading List"))
        act("copy-link", self._copy_link)
        act("email-link", self._email_link)
        act("print", self._print)
        act("save-page", self._save_file)
        act("inspect", lambda: self.active.address and self.active.view.get_inspector().show())
        act("fullscreen", lambda: self.unfullscreen() if self.is_fullscreen() else self.fullscreen())
        act("ctx-close", lambda: self.close_tab(self.ctx))
        act("ctx-close-others", lambda: [self.close_tab(t) for t in list(self.tabs)
                                         if t is not self.ctx and not t.pin])
        act("ctx-duplicate", lambda: self.new_tab(self.ctx.address or None, after=self.ctx))
        act("ctx-pin", lambda: self.pin(self.ctx))
        act("pin-page", lambda: self.pin(self.active))
        act("downloads", self.toggle_downloads)
        act("ctx-window", lambda: self.tear_off(self.ctx))
        act("ctx-pip", lambda: self.ctx.toggle_pip())
        act("pip", lambda: self.active.toggle_pip())
        act("logins", lambda: self.key_btn.get_visible() and self.key_btn.popup())
        act("ctx-mute", lambda: self.ctx.toggle_mute())

    def _share_menu(self):
        m, a, b = Gio.Menu(), Gio.Menu(), Gio.Menu()
        a.append("Copy Link", "win.copy-link")
        a.append("Email Link…", "win.email-link")
        b.append("Add to Reading List", "win.add-reading")
        b.append("Add Bookmark", "win.add-bookmark")
        b.append("Add to Favorites", "win.add-favorite")
        b.append("Pin to Sidebar", "win.pin-page")
        m.append_section(None, a)
        m.append_section(None, b)
        return m

    def _page_menu(self):
        m = Gio.Menu()
        zoom = Gio.MenuItem()
        zoom.set_attribute_value("custom", GLib.Variant("s", "zoom"))
        sections = [
            [("Show Reader", "win.reader"), ("Find on Page…", "win.find")],
            [("Picture in Picture", "win.pip")],
            [("New Window", "app.new-window"), ("New Private Window", "app.new-private"),
             ("Reopen Closed Tab", "win.reopen-tab")],
            [("Bookmarks", "win.bookmarks"), ("Reading List", "win.reading-list"), ("History", "win.history"),
             ("Downloads", "win.downloads")],
            [("Print…", "win.print"), ("Save Page As…", "win.save-page"), ("Web Inspector", "win.inspect")],
            [("Settings…", "app.settings"), ("Quit Meridian", "app.quit")]]
        first = Gio.Menu()
        first.append_item(zoom)
        m.append_section(None, first)
        for items in sections:
            s = Gio.Menu()
            for text, action in items:
                s.append(text, action)
            m.append_section(None, s)
        pop = Gtk.PopoverMenu.new_from_model(m)
        pop.set_has_arrow(False)
        pop.set_halign(Gtk.Align.START)
        self.zoom_label = Gtk.Button(label="100%", hexpand=True, action_name="win.zoom-reset",
                                     tooltip_text="Actual size")
        pop.add_child(box(Gtk.Button(label="A−", action_name="win.zoom-out", tooltip_text="Zoom out"),
                          self.zoom_label,
                          Gtk.Button(label="A+", action_name="win.zoom-in", tooltip_text="Zoom in"),
                          spacing=6, css=("zoomrow",), margin_start=4, margin_end=4, margin_top=3,
                          margin_bottom=3), "zoom")
        self.page_btn.set_popover(pop)

    def _history_menus(self):
        """Right-click on Back or Forward lists the pages behind it."""
        for btn, sign in ((self.back, -1), (self.fwd, 1)):
            def pop(btn=btn, sign=sign):
                bf = self.active.view.get_back_forward_list()
                items = bf.get_back_list() if sign < 0 else bf.get_forward_list()
                m = Gio.Menu()
                for i, item in enumerate(items[:12], 1):
                    m.append((item.get_title() or item.get_uri())[:60].replace("_", "__"),
                             f"win.jump({i * sign})")
                if items:
                    self._popup(m, btn, 0, btn.get_height())
            on_click(btn, pop, 3)

    def _popup(self, model, parent, x, y):
        p = Gtk.PopoverMenu.new_from_model(model)
        p.set_has_arrow(False)
        p.set_halign(Gtk.Align.START)
        p.set_parent(parent)
        r = Gdk.Rectangle()
        r.x, r.y, r.width, r.height = int(x), int(y), 1, 1
        p.set_pointing_to(r)
        p.connect("closed", lambda *_: GLib.timeout_add(300, lambda: p.unparent() and False))
        p.popup()

    def tab_menu(self, tab, x, y):
        self.ctx = tab
        m, a, b = Gio.Menu(), Gio.Menu(), Gio.Menu()
        a.append("Close Tab", "win.ctx-close")
        a.append("Close Other Tabs", "win.ctx-close-others")
        b.append("Duplicate Tab", "win.ctx-duplicate")
        if tab.address:
            b.append("Pin to Sidebar", "win.ctx-pin")
        if len(self.tabs) > 1:
            b.append("Move to New Window", "win.ctx-window")
        if tab.pip or tab.media and tab.media.get("ratio"):
            b.append("Leave Picture in Picture" if tab.pip else "Picture in Picture", "win.ctx-pip")
        b.append("Unmute Tab" if tab.view.get_is_muted() else "Mute Tab", "win.ctx-mute")
        m.append_section(None, a)
        m.append_section(None, b)
        self._popup(m, tab.button, x, y)

    # ======================================================================
    # Tabs
    # ======================================================================
    def new_tab(self, uri=None, related=None, after=None, select=True, title="", pin=None, lazy=False):
        tab = Tab(self, uri, title, related, pin)
        self.tabs.insert(self.tabs.index(after) + 1 if after in self.tabs else len(self.tabs), tab)
        self.pages.add_child(tab.stack)
        self._relayout()
        if uri and lazy:
            tab.pending = uri
        elif uri:
            tab.load(uri)
        self.app.extensions.tab_event("tabs.onCreated", tab)
        if select:
            self.select(tab)
            if not uri and not related:
                self.edit_address()
        self.save_session()
        return tab

    def _relayout(self):
        """Show ordinary tabs as rows, in order. Tabs opened from a pinned tile
        are represented by that tile instead."""
        pins = [p["url"] for p in self.store.data["pins"]]
        for tab in self.tabs:
            if tab.pin not in pins:
                tab.pin = None
        self.tabs.sort(key=lambda t: pins.index(t.pin) if t.pin else len(pins))
        prev = None
        for tab in self.tabs:
            row = tab.button
            if tab.pin:
                if row.get_parent():
                    self.tab_list.remove(row)
                continue
            if not row.get_parent():
                self.tab_list.append(row)
            if row.get_prev_sibling() is not prev:
                self.tab_list.reorder_child_after(row, prev)
            prev = row
        self._fill_pins()

    def move_tab(self, tab, index):
        pinned = [t for t in self.tabs if t.pin]
        rows = [t for t in self.tabs if not t.pin]
        index = max(0, min(index, len(rows) - 1))
        if tab.pin or rows[index] is tab:
            return
        rows.remove(tab)
        rows.insert(index, tab)
        self.tabs = pinned + rows
        self._relayout()
        self.save_session()

    def row_at(self, y):
        """Which place among the rows is at this height of the list."""
        rows = [t for t in self.tabs if not t.pin]
        for i, t in enumerate(rows):
            ok, b = t.button.compute_bounds(self.tab_list)
            if ok and y < b.get_y() + b.get_height():
                return i
        return len(rows)

    # -- moving to another window ---------------------------------------------
    def tear_off(self, tab):
        if tab in self.tabs and len(self.tabs) > 1:
            self.app.new_window(self.is_private, tab=tab)

    def take(self, tab, row=None):
        """Brings a tab here from another window, page and all, without reloading it."""
        old = tab.win
        if old is self:
            self.move_tab(tab, row)
            return
        ext, place = self.app.extensions, old.tabs.index(tab)
        old_id = old.get_id()
        old._let_go(tab)
        tab.win, tab.pin = self, None
        pinned = sum(1 for t in self.tabs if t.pin)
        self.tabs.insert(len(self.tabs) if row is None else pinned + row, tab)
        self.pages.add_child(tab.stack)
        ext.tab_event("tabs.onDetached", tab, tab.id, {"oldWindowId": old_id, "oldPosition": place})
        self._relayout()
        ext.tab_event("tabs.onAttached", tab, tab.id,
                      {"newWindowId": self.get_id(), "newPosition": self.tabs.index(tab)})
        self.select(tab)
        self.media.sync()
        if old.tabs:
            self.save_session()
        else:
            GLib.timeout_add(150, lambda: old.close() and False)     # once the drag from it is over

    def _let_go(self, tab):
        """Takes a tab out of this window, which is left with an empty list if it was the last."""
        i = self.tabs.index(tab)
        self.tabs.remove(tab)
        if tab is self.active:
            self.close_find()
            self.stop_editing()
            self.show_status("")
            if self.tabs:
                self.active = None
                self.select(self.tabs[min(i, len(self.tabs) - 1)])
        tab.button.remove_css_class("active")
        if tab.button.get_parent():
            self.tab_list.remove(tab.button)
        self.pages.remove(tab.stack)
        self.media.sync()
        self._relayout()
        if self.tabs and self.body.get_visible_child_name() == "overview":
            self._fill_overview()

    # -- pinned sites -------------------------------------------------------
    def _fill_pins(self):
        clear(self.pin_grid)
        pins = self.store.data["pins"]
        self.pin_grid.set_visible(bool(pins))
        for i, p in enumerate(pins):
            tab = next((t for t in self.tabs if t.pin == p["url"]), None)
            css = ["pin"] + (["open"] if tab else []) + (["active"] if tab and tab is self.active else [])
            b = Gtk.Button(css_classes=css, hexpand=True, focus_on_click=False, tooltip_text=p["title"],
                           child=favicon(self.store, p["url"], 20, p["title"]))
            b.update_property([Gtk.AccessibleProperty.LABEL], [p["title"]])
            b.connect("clicked", lambda _b, p=p: self.open_pin(p))
            if tab:
                on_click(b, lambda tab=tab: self.close_tab(tab), 2)
            on_click(b, lambda b=b, p=p, tab=tab: self._pin_menu(b, p, tab), 3)
            self.pin_grid.attach(b, i % 3, i // 3, 1, 1)

    def open_pin(self, p):
        tab = next((t for t in self.tabs if t.pin == p["url"]), None)
        if tab:
            self.select(tab)
        else:
            self.new_tab(p["url"], title=p["title"], pin=p["url"])

    def _pin_menu(self, button, p, tab):
        m, group = Gio.Menu(), Gio.SimpleActionGroup()

        def add(name, title, fn):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: fn())
            group.add_action(a)
            m.append(title, f"pin.{name}")

        def shift(step):
            pins = self.store.data["pins"]
            i = pins.index(p)
            pins.insert(max(0, min(i + step, len(pins) - 1)), pins.pop(i))
            self.store.changed()
        if tab and tab.address != p["url"]:
            add("home", "Go to Pinned Page", lambda: (self.select(tab), tab.load(p["url"])))
        if tab:
            add("close", "Close Tab", lambda: self.close_tab(tab))
        pins = self.store.data["pins"]
        if p in pins and pins.index(p) > 0:
            add("left", "Move Left", lambda: shift(-1))
        if p in pins and pins.index(p) < len(pins) - 1:
            add("right", "Move Right", lambda: shift(1))
        add("unpin", "Unpin", lambda: self.store.remove("pins", p["url"]))
        # On the grid, because tiles are rebuilt while the menu is closing.
        self.pin_grid.insert_action_group("pin", group)
        ok, b = button.compute_bounds(self.pin_grid)
        self._popup(m, self.pin_grid, b.get_x() + 8, b.get_y() + b.get_height())

    def pin(self, tab):
        if not tab.address or tab.pin:
            return
        url = tab.address
        if not any(t.pin == url for t in self.tabs):
            tab.pin = url
        self.store.add("pins", url, tab.title)
        self._relayout()
        self.save_session()

    def select(self, tab):
        self.body.set_visible_child_name("pages")
        if tab is self.active:
            return
        if self.active and self.active in self.tabs:
            self.active.capture()
            self.active.last_used = time.monotonic()
            self.active.button.remove_css_class("active")
        self.close_find()
        self.stop_editing()
        self.login_offer.hide_now()
        self.active = tab
        tab.button.add_css_class("active")
        # Hiding a focused widget makes GTK pick a new focus on its own later.
        self.set_focus(None)
        self.sync(tab)
        tab.wake()
        if tab.address and not tab.pip:
            tab.view.grab_focus()
        self._fill_pins()
        self.media.sync()
        self.fill_extensions()
        self.app.extensions.tab_event("tabs.onActivated", tab, {"tabId": tab.id, "windowId": self.get_id()})
        GLib.timeout_add(60, self._reveal_active)

    def _reveal_active(self):
        if self.active and self.active.button.get_parent():
            ok, b = self.active.button.compute_bounds(self.tab_list)
            if ok:
                self.tab_scroll.get_vadjustment().clamp_page(b.get_y(), b.get_y() + b.get_height())
        return False

    def close_tab(self, tab):
        # try_close lets the page show its "leave this page?" prompt.
        if tab.address and not tab.pending and not tab.error_for and tab.view.get_is_web_process_responsive():
            tab.view.try_close()
        else:
            self.drop_tab(tab)

    def drop_tab(self, tab):
        if tab not in self.tabs:
            return
        i = self.tabs.index(tab)
        if tab.address:
            self.closed_tabs.append((tab.address, tab.title))
        self.tabs.remove(tab)
        if not self.tabs:
            self.tabs.append(tab)
            self.close()
            return
        if tab is self.active:
            self.active = None
            overview = self.body.get_visible_child_name() == "overview"
            self.select(self.tabs[min(i, len(self.tabs) - 1)])
            if overview:
                self.body.set_visible_child_name("overview")
        if tab.button.get_parent():
            self.tab_list.remove(tab.button)
        self.pages.remove(tab.stack)
        self.app.extensions.tab_gone(tab)
        tab.dispose()
        self.media.sync()
        self._relayout()
        if self.body.get_visible_child_name() == "overview":
            self._fill_overview()
        self.save_session()

    def reopen(self):
        if self.closed_tabs:
            uri, title = self.closed_tabs.pop()
            self.new_tab(uri, title=title)

    def _cycle(self, step):
        self.select(self.tabs[(self.tabs.index(self.active) + step) % len(self.tabs)])

    def _tab_number(self, n):
        if n == 9:
            self.select(self.tabs[-1])
        elif n <= len(self.tabs):
            self.select(self.tabs[n - 1])

    def save_session(self):
        self.app.save_session()

    # ======================================================================
    # Keeping the chrome in step with the active tab
    # ======================================================================
    def sync(self, tab):
        if tab is not self.active:
            return
        if tab.address or tab.view.get_uri():
            self.pages.set_visible_child(tab.stack)
        else:
            if self.pages.get_visible_child_name() != "start" or not self.start.get_first_child():
                self.fill_start()
            self.pages.set_visible_child_name("start")
        v = tab.view
        for name, on in (("back", v.can_go_back() or tab.reading), ("forward", v.can_go_forward()),
                         ("reader", tab.can_read), ("find", bool(tab.address)),
                         ("print", bool(tab.address)), ("save-page", bool(tab.address)),
                         ("copy-link", bool(tab.address)), ("email-link", bool(tab.address)),
                         ("add-bookmark", bool(tab.address)), ("add-favorite", bool(tab.address)),
                         ("pin-page", bool(tab.address) and not tab.pin),
                         ("add-reading", bool(tab.address)), ("inspect", bool(tab.address))):
            self.lookup_action(name).set_enabled(bool(on))
        self.reload_btn.set_visible(bool(tab.address))
        self.key_btn.set_visible(self.store.pref("gopass") and gopass.installed()
                                 and tab.address.startswith(("http://", "https://")) and not tab.error_for)
        self.lookup_action("pip").set_enabled(bool(tab.address) and not tab.pending)
        self.sync_media(tab)
        self.share_btn.set_sensitive(bool(tab.address))
        loading = v.is_loading()
        self.reload_btn.get_child().set_name_("close" if loading else "reload")
        self.reload_btn.set_tooltip_text("Stop" if loading else "Reload")
        self.reader_btn.set_visible(tab.can_read)
        self.reader_btn.set_css_classes(["tool", "accent"] if tab.reading else ["tool"])

        text, css = "Search or enter website name", ["shown", "placeholder"]
        if tab.address:
            text, css = host_of(tab.address) or tab.address, ["shown"]
            if tab.address.startswith(EXTENSION + ":"):
                x = self.app.extensions.by_key(host_of(tab.address))
                text = f"Extension — {x.name}" if x else "Extension"
            if tab.address.startswith("http://") and host_of(tab.address) not in ("localhost", "127.0.0.1"):
                text = "Not Secure — " + text
        elif self.is_private:
            text = "Private — Search or enter website name"
        self.shown.set_label(text)
        self.shown.set_css_classes(css)
        self.shown_btn.set_tooltip_text(tab.address or text)
        self.zoom_label.set_label(f"{round(tab.zoom * 100)}%")
        self.sync_add()
        self.sync_title(tab)
        self.sync_progress(tab)
        self.sync_tint(tab)

    def sync_media(self, tab):
        if tab is self.active:
            self.pip_btn.set_visible(bool(tab.pip or tab.media and tab.media.get("ratio")))
            self.pip_btn.set_tooltip_text("Leave Picture in Picture" if tab.pip else "Picture in Picture")

    def sync_title(self, tab):
        if tab is self.active:
            self.set_title(f"{tab.label()} — Meridian" + (" (Private)" if self.is_private else ""))

    def icon_changed(self):
        self._fill_pins()

    def sync_progress(self, tab):
        if tab is self.active:
            self.progress.set_visible(tab.view.is_loading())
            self.progress.set_fraction(tab.view.get_estimated_load_progress())

    def sync_tint(self, tab):
        """Let the page's theme colour flow into the toolbar, like Safari."""
        if tab is not self.active:
            return
        css, dark = "", None
        if (self.store.pref("tint_toolbar") and tab.address and not tab.error_for
                and not tab.reading and not self.is_private):
            ok, c = tab.view.get_theme_color()
            if ok and c.alpha > 0.9:
                css = f".{self.tint_class} {{ background: {c.to_string()}; }}"
                dark = 0.299 * c.red + 0.587 * c.green + 0.114 * c.blue < 0.55
        if css != getattr(self, "_tint_css", None):
            self._tint_css = css
            self.tint.load_from_string(css)
        for part in (self.chrome, self.side_strip):
            for name in ("light", "dark"):
                part.remove_css_class(name)
            if dark is not None:
                part.add_css_class("dark" if dark else "light")

    def apply_theme(self):
        dark = self.is_private or self.app.is_dark()
        self.remove_css_class("light" if dark else "dark")
        self.add_css_class("dark" if dark else "light")
        (self.remove_css_class if self.store.pref("own_frame") else self.add_css_class)("plain-frame")

    def refresh(self):
        self.apply_theme()
        self._relayout()
        if self.active:
            self.sync(self.active)
            if not self.active.address:
                self.fill_start()
        self._fill_side()

    def _sync_lights(self):
        shown = self.side.get_reveal_child()
        self.lights.set_visible(not shown and not self.is_fullscreen())
        self.side_lights.set_visible(not self.is_fullscreen())
        self.side_btn.set_visible(not shown)
        self.dl_btn.set_visible(not shown and bool(self.app.downloads))
        # GtkRevealer rounds its width up by a pixel, which shows as a line.
        done = shown and self.side.get_child_revealed()
        (self.side.add_css_class if done else self.side.remove_css_class)("open")

    def page_fullscreen(self, on):
        self.in_page_fullscreen = on
        self.toolbar.set_visible(not on)
        self.side.set_visible(not on)
        self.show_status("")
        self.dl_panel.set_visible(False)

    # ======================================================================
    # Address field
    # ======================================================================
    def edit_address(self):
        self.body.set_visible_child_name("pages")
        self.choices, self.picked = [], -1
        self._quiet = True
        self.entry.set_text(self.active.address)
        self._quiet = False
        self.addr_stack.set_visible_child_name("edit")
        self.addr.add_css_class("editing")
        self.entry.grab_focus()
        self.entry.select_region(0, -1)

    def stop_editing(self):
        self.suggest.set_visible(False)
        self.addr_stack.set_visible_child_name("show")
        self.addr.remove_css_class("editing")

    def _entry_left(self):
        if self.is_active() and not self.entry.get_focus_child():
            focus = self.get_focus()
            if not (focus and focus.is_ancestor(self.entry)):
                self.stop_editing()
        return False

    def _entry_key(self, _c, key, _code, mods):
        if key == Gdk.KEY_Escape:
            if self.suggest.get_visible():
                self.suggest.set_visible(False)
                self.choices, self.picked = [], -1
            else:
                self.stop_editing()
                if self.active.address:
                    self.active.view.grab_focus()
            return True
        if key in (Gdk.KEY_Down, Gdk.KEY_Up) and self.choices:
            step = 1 if key == Gdk.KEY_Down else -1
            self._pick(max(-1, min(self.picked + step, len(self.choices) - 1)))
            return True
        return False

    def _suggest(self):
        if getattr(self, "_quiet", False):
            return
        text = self.entry.get_text().strip()
        clear(self.suggest)
        self.choices, self.rows, self.picked = [], [], -1
        if not text:
            self.suggest.set_visible(False)
            return

        def head(title):
            self.suggest.append(label(title, css=("head",)))

        def row(icon, title, detail, target):
            i = len(self.choices)
            r = box(icon, label(title), label(detail, css=("dim",), hexpand=True), spacing=8, css=("row",))
            motion = Gtk.EventControllerMotion()
            motion.connect("enter", lambda *_: self._pick(i))
            r.add_controller(motion)
            # Act on press: releasing would first move focus and hide the list.
            g = Gtk.GestureClick()
            g.connect("pressed", lambda *_: self._go(target))
            r.add_controller(g)
            self.choices.append(target)
            self.rows.append(r)
            self.suggest.append(r)

        url = self.store.resolve(text)
        search = self.store.search_url(text)
        if url != search:
            head("Go to Website")
            row(Icon("globe", 16), text, "", url)
        head(f"{self.store.pref('engine')} Search")
        row(Icon("search", 16), text, "", search)
        low = text.lower()
        saved = [(x["url"], x["title"]) for kind in ("favorites", "bookmarks") for x in self.store.data[kind]
                 if low in x["title"].lower() or low in x["url"].lower()]
        seen, hits = {url, search}, []
        for u, t in saved + [(h[0], h[1]) for h in self.store.history(text, 12, "visits")]:
            if u not in seen:
                seen.add(u)
                hits.append((u, t))
        if hits:
            head("Bookmarks and History")
            for u, t in hits[:6]:
                row(favicon(self.store, u, 16), t or host_of(u), host_of(u), u)
        self._pick(0)
        ok, b = self.addr.compute_bounds(self.root_overlay)
        if ok:
            self.suggest.set_margin_start(int(b.get_x()))
            self.suggest.set_margin_top(int(b.get_y() + b.get_height() + 6))
            self.suggest.set_size_request(int(b.get_width()), -1)
        self.suggest.set_visible(True)

    def _pick(self, i):
        self.picked = i
        for n, r in enumerate(self.rows):
            (r.add_css_class if n == i else r.remove_css_class)("picked")

    def _go(self, target=None):
        if not target:
            target = (self.choices[self.picked] if 0 <= self.picked < len(self.choices)
                      else self.store.resolve(self.entry.get_text()))
        if target:
            self.stop_editing()
            self.active.load(target)
            self.active.view.grab_focus()

    # ======================================================================
    # Page commands
    # ======================================================================
    def _go_history(self, step):
        tab = self.active
        if tab.reading and step < 0:
            tab.toggle_reader()
        elif step < 0:
            tab.view.go_back()
        else:
            tab.view.go_forward()

    def _jump(self, n):
        item = self.active.view.get_back_forward_list().get_nth_item(n)
        if item:
            self.active.view.go_to_back_forward_list_item(item)

    def _reload_or_stop(self):
        if self.active.view.is_loading():
            self.active.view.stop_loading()
        elif self.active.address:
            self.active.reload()

    def _zoom(self, step):
        steps = [.5, .67, .75, .8, .9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3]
        tab = self.active
        i = min(range(len(steps)), key=lambda n: abs(steps[n] - tab.zoom))
        level = 1 if step == 0 else steps[max(0, min(i + step, len(steps) - 1))]
        tab.zoom = level
        for v in (tab.view, tab.reader):
            if v:
                v.set_zoom_level(level)
        self.zoom_label.set_label(f"{round(level * 100)}%")

    def _body_key(self, _c, key, _code, _mods):
        if key == Gdk.KEY_Escape and self.body.get_visible_child_name() == "overview":
            self.toggle_overview()
            return True
        return False

    def _save_page(self, kind, message):
        self.store.add(kind, self.active.address, self.active.title)
        self.toast(message)

    def _copy_link(self):
        self.get_clipboard().set(self.active.address)
        self.toast("Link copied")

    def _email_link(self):
        esc = GLib.uri_escape_string
        uri = f"mailto:?subject={esc(self.active.title, None, True)}&body={esc(self.active.address, None, True)}"
        Gtk.UriLauncher.new(uri).launch(self, None, None)

    def _current_view(self):
        return self.active.reader if self.active.reading else self.active.view

    def _print(self):
        WebKit.PrintOperation.new(self._current_view()).run_dialog(self)

    def _save_file(self):
        def picked(dlg, res):
            try:
                f = dlg.save_finish(res)
            except GLib.Error:
                return
            view.save_to_file(f, WebKit.SaveMode.MHTML, None, saved)

        def saved(v, res):
            try:
                v.save_to_file_finish(res)
                self.toast("Page saved")
            except GLib.Error as e:
                self.toast(f"Couldn’t save the page: {e.message}")
        view = self.active.view
        name = "".join(c for c in self.active.label() if c not in '/\\:*?"<>|')[:80]
        Gtk.FileDialog(initial_name=f"{name}.mhtml").save(self, None, picked)

    def toast(self, text):
        self.toast_label.set_label(text)
        self.toast_label.set_visible(True)
        if getattr(self, "_toast_id", 0):
            GLib.source_remove(self._toast_id)

        def hide():
            self._toast_id = 0
            self.toast_label.set_visible(False)
            return False
        self._toast_id = GLib.timeout_add(1800, hide)

    def show_status(self, text):
        self.status.set_label(f"  {text}  ")
        self.status.set_visible(bool(text))

    # -- find on page -------------------------------------------------------
    def open_find(self):
        self.findbar.set_visible(True)
        self.find_entry.grab_focus()
        self.find_entry.select_region(0, -1)
        self._find()

    def close_find(self):
        if self.findbar.get_visible():
            self.findbar.set_visible(False)
            if self.active and self.active in self.tabs:
                self._current_view().get_find_controller().search_finish()
                self._current_view().grab_focus()

    def _find(self):
        fc = self._current_view().get_find_controller()
        if not getattr(fc, "_wired", False):
            fc._wired = True
            fc.connect("counted-matches", lambda _f, n: self.find_info.set_label(
                "Not found" if n == 0 else f"{n} match" + ("es" if n > 1 else "")))
        text = self.find_entry.get_text()
        if text:
            opts = WebKit.FindOptions.CASE_INSENSITIVE | WebKit.FindOptions.WRAP_AROUND
            fc.count_matches(text, opts, 9999)
            fc.search(text, opts, 9999)
        else:
            fc.search_finish()
            self.find_info.set_label("")

    def _find_step(self, step):
        if self.findbar.get_visible():
            fc = self._current_view().get_find_controller()
            fc.search_next() if step > 0 else fc.search_previous()

    # ======================================================================
    # Sidebar
    # ======================================================================
    def _sidebar(self):
        self.side_lights = TrafficLights(self)
        head = Gtk.WindowHandle(child=Gtk.CenterBox(
            css_classes=["sidehead"], start_widget=self.side_lights,
            end_widget=icon_button("sidebar", "Hide sidebar", action="win.sidebar")))
        # Home: pinned tiles, then tabs
        self.pin_grid = Gtk.Grid(column_homogeneous=True, column_spacing=7, row_spacing=7,
                                 margin_bottom=8, css_classes=["pins"])
        new = Gtk.Button(css_classes=["item", "newtab"], action_name="win.new-tab", focus_on_click=False,
                         child=box(Icon("plus", 14), label("New Tab"), spacing=9))
        self.tab_list = box(vertical=True, spacing=1)
        self.tab_scroll = scroller(self.tab_list)
        tabdrag.accept(self, self.tab_scroll)
        home = box(self.pin_grid, new, self.tab_scroll, vertical=True, spacing=2,
                   margin_start=8, margin_end=8, margin_top=4)

        # Bookmarks, Reading List and History
        self.side_filter = Gtk.Entry(placeholder_text="Search", hexpand=True)
        self.side_filter.connect("changed", lambda *_: self._fill_side_list())
        self.side_search = box(Icon("search", 14), self.side_filter, spacing=4, css=("side-search",))
        self.side_title = label(css=("sidetitle",), hexpand=True)
        self.side_clear = Gtk.Button(label="Clear", css_classes=["accent"], tooltip_text="Clear history")
        self.side_clear.connect("clicked", lambda *_: self.app.confirm_clear(self))
        top = box(icon_button("back", "Back to tabs", lambda: self.show_side("home"), size=15),
                  self.side_title, self.side_clear, spacing=4, margin_start=8, margin_end=12, margin_bottom=6)
        self.side_list = box(vertical=True, spacing=1, margin_start=8, margin_end=8, margin_bottom=10)
        self.side_stack = Gtk.Stack(vexpand=True)
        self.side_stack.add_named(home, "home")
        self.side_stack.add_named(box(top, self.side_search, scroller(self.side_list), vertical=True), "list")

        def collection(icon, tip, page):
            return icon_button(icon, tip, lambda: self.show_side("home" if self.side_page == page else page), size=17)
        self.side_dl = icon_button("download", "Downloads", self.toggle_downloads)
        foot = Gtk.CenterBox(css_classes=["sidefoot"],
                             start_widget=icon_button("gear", "Settings", action="app.settings", size=17),
                             center_widget=box(collection("book", "Bookmarks", "bookmarks"),
                                               collection("glasses", "Reading List", "reading"),
                                               collection("clock", "History", "history"), spacing=2),
                             end_widget=self.side_dl)
        self.media = MediaStack(self)
        return box(head, self.side_stack, self.media, foot, vertical=True, css=("sidepanel",), width_request=250)

    def toggle_sidebar(self):
        on = not self.side.get_reveal_child()
        self.side.set_reveal_child(on)
        self.dl_panel.set_visible(False)
        self._sync_lights()
        self.store.set_pref("sidebar_open", on)

    def show_side(self, page):
        self.side_page = page
        self.side_filter.set_text("")
        if not self.side.get_reveal_child():
            self.toggle_sidebar()
        self._fill_side()

    def _side_item(self, icon, title, fn, detail="", remove=None, active=False, tip=None):
        text = box(label(title), vertical=True, hexpand=True, valign=Gtk.Align.CENTER)
        if detail:
            text.append(label(detail, css=("dim", "small")))
        r = Gtk.Button(child=box(icon, text, spacing=8), css_classes=["item"] + (["active"] if active else []),
                       tooltip_text=tip or title)
        r.connect("clicked", lambda *_: fn())
        if remove:
            # Overlaid rather than nested: a button inside a button is not clickable.
            ov = Gtk.Overlay(child=r, css_classes=["wrap"])
            text.set_margin_end(20)
            x = icon_button("close", "Remove", remove, size=10, weight=2, css=("remove",))
            x.set_halign(Gtk.Align.END)
            x.set_valign(Gtk.Align.CENTER)
            x.set_margin_end(8)
            ov.add_overlay(x)
            r = ov
        self.side_list.append(r)

    def _fill_side(self):
        page = self.side_page
        self.side_stack.set_visible_child_name("home" if page == "home" else "list")
        if page == "home":
            return
        self.side_clear.set_visible(page == "history")
        self.side_title.set_label({"history": "History", "bookmarks": "Bookmarks",
                                   "reading": "Reading List"}.get(page, ""))
        self._fill_side_list()

    def _fill_side_list(self):
        clear(self.side_list)
        page, text = self.side_page, self.side_filter.get_text().lower().strip()
        section = lambda t: self.side_list.append(label(t, css=("section",)))
        if page == "history":
            day = None
            for url, title, _n, last in self.store.history(text, 250):
                d = self._day(last)
                if d != day:
                    day = d
                    section(d)
                self._side_item(favicon(self.store, url, 16), title or host_of(url),
                                lambda url=url: self.open_here(url), host_of(url), tip=url,
                                remove=lambda url=url: (self.store.forget(url), self._fill_side_list()))
        else:
            if page == "bookmarks" and self.store.data["favorites"]:
                section("Favorites")
                self._saved_items("favorites", text)
                section("Bookmarks")
            self._saved_items(page, text)
        if not self.side_list.get_first_child() or (page == "bookmarks" and not self.store.data["bookmarks"]):
            hint = {"history": "Pages you visit appear here.",
                    "bookmarks": "Press Ctrl+D to bookmark a page.",
                    "reading": "Save pages here from the Share menu to read later."}[page]
            self.side_list.append(label("No matches" if text else hint, css=("dim",), ellipsize=False,
                                        wrap=True, margin_start=10, margin_end=10, margin_top=6))

    def _saved_items(self, kind, text):
        for x in self.store.data[kind]:
            if text in x["title"].lower() or text in x["url"].lower():
                self._side_item(favicon(self.store, x["url"], 16), x["title"],
                                lambda x=x: self.open_here(x["url"]), host_of(x["url"]), tip=x["url"],
                                remove=lambda x=x: self.store.remove(kind, x["url"]))

    @staticmethod
    def _day(stamp):
        day, now = time.localtime(stamp), time.localtime()
        if day[:3] == now[:3]:
            return "Today"
        if day[:3] == time.localtime(time.time() - 86400)[:3]:
            return "Yesterday"
        return time.strftime("%A, %e %B" if day[0] == now[0] else "%e %B %Y", day)

    def open_here(self, url):
        self.body.set_visible_child_name("pages")
        self.stop_editing()
        self.active.load(url)

    # ======================================================================
    # Start page
    # ======================================================================
    def _start_options(self):
        rows = box(label("Start Page", css=("poptitle",)), vertical=True, spacing=8, margin_start=6,
                   margin_end=6, margin_bottom=8, width_request=220)
        for text, key in (("Favorites", "show_favorites"), ("Frequently Visited", "show_frequent"),
                          ("Privacy Report", "show_privacy"), ("Reading List", "show_reading")):
            rows.append(self.app.switch_row(text, key))
        return Gtk.Popover(has_arrow=False, child=rows)

    def _tiles(self, items, removable):
        flow = Gtk.FlowBox(homogeneous=True, max_children_per_line=6, min_children_per_line=3,
                           selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, row_spacing=6)
        for x in items:
            b = Gtk.Button(css_classes=["fav"], tooltip_text=x["url"], child=box(
                favicon(self.store, x["url"], 64, x["title"]),
                label(x["title"], css=("name",), xalign=0.5, max_width_chars=12),
                vertical=True, spacing=7))
            b.connect("clicked", lambda _b, u=x["url"]: self.open_here(u))
            on_click(b, lambda u=x["url"]: self.new_tab(u, select=False, after=self.active), 2)
            if removable:
                def menu(b=b, u=x["url"]):
                    m = Gio.Menu()
                    grp = Gio.SimpleActionGroup()
                    a = Gio.SimpleAction.new("remove", None)
                    a.connect("activate", lambda *_: self.store.remove("favorites", u))
                    grp.add_action(a)
                    b.insert_action_group("fav", grp)
                    m.append("Remove from Favorites", "fav.remove")
                    self._popup(m, b, 40, 40)
                on_click(b, menu, 3)
            c = Gtk.FlowBoxChild(child=b, focusable=False)
            flow.append(c)
        return flow

    def fill_start(self):
        clear(self.start)
        p = self.store.pref

        def section(title, widget):
            self.start.append(box(label(title, css=("heading",)), widget, vertical=True, spacing=12))
        if self.is_private:
            self.start.append(box(
                label("Private Browsing", css=("big",)),
                label("Pages you open in this window are not added to history, and cookies and other "
                      "website data are discarded when it closes. Downloads and bookmarks are kept.",
                      css=("dim",), ellipsize=False, wrap=True),
                vertical=True, spacing=8, css=("card",)))
        if p("show_favorites") and self.store.data["favorites"]:
            section("Favorites", self._tiles(self.store.data["favorites"], True))
        frequent = self.store.frequent() if p("show_frequent") and not self.is_private else []
        if frequent:
            section("Frequently Visited", self._tiles(frequent, False))
        if p("show_privacy") and not self.is_private:
            count = label("–", css=("big",))
            text = label("Checking for cross-site trackers…", css=("dim",), ellipsize=False, wrap=True,
                         hexpand=True)
            section("Privacy Report", box(Icon("shield", 26), count, text, spacing=14, css=("card",)))
            self._privacy(count, text)
        if p("show_reading") and self.store.data["reading"]:
            flow = Gtk.FlowBox(homogeneous=True, max_children_per_line=2, min_children_per_line=1,
                               selection_mode=Gtk.SelectionMode.NONE, column_spacing=12, row_spacing=12)
            for x in self.store.data["reading"][-6:][::-1]:
                b = Gtk.Button(css_classes=["card"], tooltip_text=x["url"], child=box(
                    favicon(self.store, x["url"], 24),
                    box(label(x["title"], max_width_chars=30),
                        label(host_of(x["url"]), css=("dim", "small")), vertical=True), spacing=12))
                b.connect("clicked", lambda _b, u=x["url"]: self.open_here(u))
                flow.append(Gtk.FlowBoxChild(child=b, focusable=False))
            section("Reading List", flow)

    def _privacy(self, count, text):
        if not self.store.pref("prevent_tracking"):
            count.set_visible(False)
            text.set_label("Cross-site tracking prevention is turned off in Settings.")
            return

        def done(session, res):
            try:
                n = len(session.get_itp_summary_finish(res))
            except GLib.Error:
                count.set_visible(False)
                text.set_label("No tracking data is available yet.")
                return
            count.set_label(str(n))
            text.set_label("third-party domains seen trying to follow you across websites. "
                           "WebKit limits their cookies and storage.")
        self.session.get_itp_summary(None, done)

    # ======================================================================
    # Tab overview and downloads
    # ======================================================================
    def toggle_overview(self):
        if self.body.get_visible_child_name() == "overview":
            self.body.set_visible_child_name("pages")
            return
        self.stop_editing()
        self.close_find()

        def show():
            self._fill_overview()
            self.body.set_visible_child_name("overview")
        self.active.capture(show)

    def _fill_overview(self):
        self.flow.remove_all()
        for t in self.tabs:
            if t.thumb and t.address:
                pic = Gtk.Picture(paintable=t.thumb, content_fit=Gtk.ContentFit.COVER, can_shrink=True)
            else:
                inner = favicon(self.store, t.address, 64, t.label()) if t.address else Icon("star", 44)
                pic = box(inner, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
            shot = Gtk.Overlay(child=box(height_request=170, width_request=250), css_classes=["shot"])
            shot.set_overflow(Gtk.Overflow.HIDDEN)
            shot.add_overlay(pic)
            pick = Gtk.Button(child=shot, tooltip_text=t.label())
            pick.connect("clicked", lambda _b, t=t: self.select(t))
            ov = Gtk.Overlay(child=pick)
            shut = icon_button("close", "Close tab", lambda t=t: self.close_tab(t), size=11, weight=2.2,
                               css=("shut",))
            shut.set_halign(Gtk.Align.START)
            shut.set_valign(Gtk.Align.START)
            ov.add_overlay(shut)
            card = box(ov, label(t.label(), xalign=0.5, max_width_chars=26), vertical=True, spacing=9,
                       css=("ocard", "active") if t is self.active else ("ocard",))
            self.flow.append(Gtk.FlowBoxChild(child=card, focusable=False))

    def _downloads_panel(self):
        """Floats above the sidebar's button, or below the toolbar's when the
        sidebar is hidden. Not a popover, so it can appear without taking focus."""
        self.dl_rows, self._dl_timer = {}, 0
        self.dl_list = box(vertical=True, spacing=2)
        self.dl_empty = label("Files you download appear here.", css=("dim",), xalign=.5,
                              margin_top=16, margin_bottom=18)
        self.dl_scroll = Gtk.ScrolledWindow(child=self.dl_list, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                            propagate_natural_height=True, max_content_height=400)
        self.dl_clear = Gtk.Button(label="Clear", css_classes=["accent"], tooltip_text="Remove finished items")
        self.dl_clear.connect("clicked", lambda *_: self.app.clear_downloads())
        head = box(label("Downloads", css=("sidetitle",), hexpand=True), self.dl_clear,
                   icon_button("folder", "Open Downloads folder", self._open_downloads, size=16),
                   spacing=8, css=("dlhead",))
        self.dl_panel = box(head, self.dl_empty, self.dl_scroll, vertical=True, visible=False,
                            css=("panel", "downloads"), width_request=320)
        # Hovering a button opens the panel; it closes once the pointer has left
        # both, with a pause so there is time to cross the gap. A click holds it.
        self._dl_held = False
        for w in (self.dl_panel, self.side_dl, self.dl_btn):
            hover = Gtk.EventControllerMotion()
            hover.connect("enter", lambda *_, w=w: self._downloads_hover(w))
            hover.connect("leave", lambda *_: self._downloads_leave())
            w.add_controller(hover)

        outside = Gtk.GestureClick(button=0, propagation_phase=Gtk.PropagationPhase.CAPTURE)

        def pressed(_g, _n, x, y):
            w = self.root_overlay.pick(x, y, Gtk.PickFlags.DEFAULT)
            while w:
                if w in (self.dl_panel, self.side_dl, self.dl_btn):
                    return
                w = w.get_parent()
            self.dl_panel.set_visible(False)
        outside.connect("pressed", pressed)
        self.root_overlay.add_controller(outside)
        return self.dl_panel

    def _open_downloads(self):
        path = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or GLib.get_home_dir()
        Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(self, None, None)

    def _keep_downloads(self):
        if self._dl_timer:
            GLib.source_remove(self._dl_timer)
            self._dl_timer = 0

    def _downloads_hover(self, widget):
        if self.dl_panel.get_visible():
            self._keep_downloads()
        elif widget is not self.dl_panel:
            self.show_downloads()

    def _downloads_leave(self):
        if self.dl_panel.get_visible() and not self._dl_held:
            self._hide_downloads_in(450)

    def _hide_downloads_in(self, delay):
        self._keep_downloads()

        def hide():
            self._dl_timer = 0
            self.dl_panel.set_visible(False)
            return False
        self._dl_timer = GLib.timeout_add(delay, hide)

    def toggle_downloads(self):
        """Click or shortcut: hold the panel open, or close a held one."""
        if self.dl_panel.get_visible() and self._dl_held:
            self._keep_downloads()
            self.dl_panel.set_visible(False)
        else:
            self.show_downloads()
            self._dl_held = True

    def show_downloads(self, briefly=False):
        if briefly and self._dl_held and self.dl_panel.get_visible():
            self.fill_downloads()
            return
        self._dl_held = False
        self._keep_downloads()
        self.fill_downloads()
        p, side = self.dl_panel, self.side.get_reveal_child()
        p.set_halign(Gtk.Align.START if side else Gtk.Align.END)
        p.set_valign(Gtk.Align.END if side else Gtk.Align.START)
        p.set_margin_start(16 if side else 0)
        p.set_margin_end(0 if side else 12)
        p.set_margin_bottom(56 if side else 0)
        p.set_margin_top(0 if side else 54)
        p.set_visible(True)
        if briefly:
            self._hide_downloads_in(4000)

    def fill_downloads(self):
        items = self.app.downloads[::-1]
        for d in list(self.dl_rows):
            if d not in items:
                self.dl_list.remove(self.dl_rows.pop(d))
        for d in reversed(items):
            if d not in self.dl_rows:
                self.dl_rows[d] = DownloadRow(self, d)
                self.dl_list.prepend(self.dl_rows[d])
            self.dl_rows[d].update(newest=d is items[0])
        self.dl_empty.set_visible(not items)
        self.dl_scroll.set_visible(bool(items))
        self.dl_clear.set_visible(any(d.state != "active" for d in items))
        self.dl_btn.set_visible(bool(items) and not self.side.get_reveal_child())
        busy = [d.fraction for d in items if d.state == "active"]
        for b in (self.side_dl, self.dl_btn):
            b.get_child().progress = sum(busy) / len(busy) if busy else None
            b.get_child().queue_draw()

    # ======================================================================
    def _on_close(self, *_):
        self._keep_downloads()
        self.media.drop()
        self.login_offer.unparent()
        self.app.window_closing(self)
        self.store.listeners.remove(self.refresh)
        Gtk.StyleContext.remove_provider_for_display(self.get_display(), self.tint)
        for t in self.tabs:
            t.dispose()
            self.app.extensions.tab_gone(t)
        return False
