"""One browser tab: its web view, reader view and tab-strip button."""
import ctypes
import json
import os
import threading
import time

from gi.repository import GdkPixbuf, Gio, GLib, Gdk, Gtk, WebKit

from . import engine, media, pages, pip, tabdrag
from .extensions import SCHEME as EXTENSION
from .store import host_of
from .widgets import Icon, box, favicon, icon_button, label

WEB_SCHEMES = ("http", "https", "file", "about", "data", "blob")
PULL = 24       # how far outside its row a tab must be dragged to come loose


class Tab:
    media_count = 0
    count = 0

    def __init__(self, win, uri=None, title="", related=None, pin=None):
        self.win, self.app, self.store = win, win.app, win.app.store
        Tab.count += 1
        self.id = Tab.count          # what extensions know it by
        self.opening = None          # address we asked for ourselves, not the page
        self._arrived = False        # a page is in place, so address changes are its own
        self.pending = None          # address to load when first shown
        self.address = uri or ""     # what the address field should represent
        self.title = title
        self.pin = pin               # address of the sidebar tile this tab belongs to
        self.thumb = None
        self.zoom = 1.0              # kept here: WebKit reports NaN before first layout
        self.error_for = None        # set while our own error page is showing
        self._own_load = False
        self.bad_cert = None
        self.can_read = False
        self.reader = None
        self.icon_url = None
        self.closed = False
        # Tabs opened from one another may share a page process.
        self.family = next((t.family for w in self.app.windows for t in w.tabs if t.view is related), self.id)
        self.last_used = time.monotonic()
        self.edited = False          # typed into, or the answer to a sent form
        self._sending = False
        self.resume = None           # (address, scroll position) from before sleeping

        self.media = None            # what is playing, as reported by media.WATCH_JS
        self.media_order = 0
        self.ucm = self.app.content_manager()
        self.ucm.connect("script-message-received::media", self._on_media)
        self.ucm.connect("script-message-received::edited", self._on_edited)

        self.ucm.connect("script-message-received::login", self._on_login_field)

        if not win.is_private:
            self.app.extensions.equip(self.ucm, self)

        props = {"settings": self.app.settings, "user_content_manager": self.ucm}
        if related:
            props["related_view"] = related
        else:
            props["network_session"] = win.session
        self.view = WebKit.WebView(hexpand=True, vexpand=True, **props)
        self.stack = Gtk.Stack(hexpand=True, vexpand=True)
        self.holder = box(self.view)     # keeps the page's place while it is in Picture in Picture
        self.pip = None
        self.stack.add_named(self.holder, "web")
        self._build_button()

        v = self.view
        v.connect("notify::title", self._on_title)
        v.connect("notify::uri", self._on_uri)
        v.connect("notify::favicon", self._on_favicon)
        v.connect("notify::estimated-load-progress", lambda *_: self.win.sync_progress(self))
        v.connect("notify::theme-color", lambda *_: self.win.sync_tint(self))
        v.connect("notify::is-playing-audio", lambda *_: self.sync_audio())
        v.connect("notify::is-muted", lambda *_: self.sync_audio())
        v.connect("load-changed", self._on_load)
        v.connect("load-failed", self._on_failed)
        v.connect("load-failed-with-tls-errors", self._on_tls)
        v.connect("web-process-terminated", self._on_crash)
        v.connect("create", self._on_create)
        v.connect("decide-policy", self._on_policy)
        v.connect("permission-request", self._on_permission)
        v.connect("context-menu", self._on_context_menu)
        v.connect("mouse-target-changed", self._on_hover)
        v.connect("enter-fullscreen", lambda *_: self.win.page_fullscreen(True))
        v.connect("leave-fullscreen", lambda *_: self.win.page_fullscreen(False))
        v.connect("close", lambda *_: self.win.drop_tab(self))

    # -- sidebar row ----------------------------------------------------------
    def _build_button(self):
        self.icon_slot = box()
        self.text = label("Start Page", hexpand=True)
        self.close_btn = icon_button("close", "Close tab", lambda: self.win.close_tab(self),
                                     size=11, weight=2, css=("close",))
        self.audio_btn = icon_button("speaker", "Mute tab", self.toggle_mute, size=14, css=("audio",))
        self.audio_btn.set_visible(False)
        for b in (self.close_btn, self.audio_btn):
            b.set_valign(Gtk.Align.CENTER)      # stay round instead of filling the row
        self.button = box(self.icon_slot, self.text, self.audio_btn, self.close_btn, spacing=8, css=("tab",))

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._on_press)
        self.button.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.connect("drag-update", self._on_drag)
        drag.connect("drag-end", self._drag_over)
        self.button.add_controller(drag)
        self.sync_button()

    def _on_press(self, gesture, _n, x, y):
        w = self.button.pick(x, y, Gtk.PickFlags.DEFAULT)
        while w and w is not self.button:
            if isinstance(w, Gtk.Button):
                return
            w = w.get_parent()
        which = gesture.get_current_button()
        if which == 1:
            self.win.select(self)
        elif which == 2:
            self.win.close_tab(self)
        elif which == 3:
            self.win.tab_menu(self, x, y)

    def _drag_over(self, *_):
        self._dragging = False

    def _on_drag(self, gesture, dx, dy):
        _ok, sx, _sy = gesture.get_start_point()
        if not -PULL < sx + dx < self.button.get_width() + PULL:
            self._dragging = False
            tabdrag.start(self, gesture)
            return
        if abs(dy) < 8 and not getattr(self, "_dragging", False):
            return
        self._dragging = True
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        _ok, _sx, sy = gesture.get_start_point()
        ok, bounds = self.button.compute_bounds(self.button.get_parent())
        if ok and bounds.get_height():
            # +1 for the gap between rows
            self.win.move_tab(self, int((bounds.get_y() + sy + dy) // (bounds.get_height() + 1)))

    def sync_button(self):
        name = self.label()
        self.text.set_label(name)
        self.button.set_tooltip_text(name if not self.address else f"{name}\n{self.address}")
        if self.icon_url != self.address or not self.icon_slot.get_first_child():
            self.icon_url = self.address
            self.set_icon()

    def set_icon(self):
        while c := self.icon_slot.get_first_child():
            self.icon_slot.remove(c)
        self.icon_slot.append(favicon(self.store, self.address, 16) if self.address
                              else Icon("star", 14))

    def label(self):
        if not self.address:
            return "Start Page"
        return self.title or host_of(self.address) or self.address

    def sync_audio(self):
        muted = self.view.get_is_muted()
        self.audio_btn.set_visible(muted or self.view.is_playing_audio())
        self.audio_btn.get_child().set_name_("muted" if muted else "speaker")
        self.audio_btn.set_tooltip_text("Unmute tab" if muted else "Mute tab")

    def toggle_mute(self):
        self.view.set_is_muted(not self.view.get_is_muted())

    # -- loading --------------------------------------------------------------
    def load(self, uri):
        self.pending = None
        self.address = self.opening = uri
        self.title = ""
        self.leave_reader()
        self.view.load_uri(uri)
        self.sync_button()
        self.win.sync(self)

    def wake(self):
        """Restored and sleeping tabs only load once they are looked at."""
        if self.pending and self.resume:
            self.pending, self.opening = None, self.address
            self.view.reload()      # rather than load(), which would add to the history
            self.win.sync(self)
        elif self.pending:
            self.load(self.pending)

    def sleep(self, scroll=0):
        """Ends the page's process. The address, title and history stay."""
        self._set_media(None)
        self.pending, self.resume = self.address, (self.address, scroll)
        self.app.extensions.tab_moved_on(self)
        self.app.extensions.tab_event("tabs.onUpdated", self, {"discarded": True})
        self.view.terminate_web_process()

    def reload(self, hard=False):
        self.leave_reader()
        if self.error_for:
            self.load(self.error_for)
        elif hard:
            self.view.reload_bypass_cache()
        else:
            self.view.reload()

    def _on_title(self, *_):
        if self.closed:
            return
        title = self.view.get_title()
        if title and not self.error_for:
            self.title = title
            self.app.extensions.tab_event("tabs.onUpdated", self, {"title": title})
            if not self.win.is_private:
                self.store.retitle(self.address, title)
        self.sync_button()
        self.win.sync_title(self)

    def _on_uri(self, *_):
        if self.closed:
            return
        uri = self.view.get_uri()
        if uri and uri != "about:blank":
            moved, self.address = self._arrived and uri != self.address, uri
            if moved:           # without a load: pushState, or a jump within the page
                self.app.extensions.tab_event("tabs.onUpdated", self, {"url": uri})
                self.app.extensions.tab_event("webNavigation.onHistoryStateUpdated", self)
            self.sync_button()
            self.win.sync(self)
            self.win.save_session()

    def _on_favicon(self, *_):
        tex = self.view.get_favicon()
        if self.closed or not tex or not self.address:
            return
        path = self.store.icon_path(self.address)
        if path and not self.win.is_private:
            try:
                tex.save_to_png(str(path))
            except GLib.Error:
                return
            self.set_icon()
        else:
            while c := self.icon_slot.get_first_child():
                self.icon_slot.remove(c)
            img = Gtk.Image.new_from_paintable(tex)
            img.set_pixel_size(16)
            self.icon_slot.append(img)
        self.win.icon_changed()

    def _on_load(self, _view, event):
        if self.closed:
            return
        ext = self.app.extensions
        if event == WebKit.LoadEvent.STARTED:
            self.can_read = self._arrived = False
            ext.tab_event("webNavigation.onBeforeNavigate", self)
            if self._own_load:
                self._own_load = False      # our error page, not a new visit
            else:
                self.error_for = None
        elif event == WebKit.LoadEvent.COMMITTED:
            self.end_pip()
            self.leave_reader()
            self._set_media(None)
            self._arrived, self.opening = True, None
            self.edited, self._sending = self._sending, False
            ext.tab_moved_on(self)
            ext.tab_event("webNavigation.onCommitted", self)
            ext.tab_event("tabs.onUpdated", self, {"status": "loading", "url": self.address})
        elif event == WebKit.LoadEvent.FINISHED and not self.error_for:
            ext.tab_event("webNavigation.onDOMContentLoaded", self)
            ext.tab_event("webNavigation.onCompleted", self)
            ext.tab_event("tabs.onUpdated", self, {"status": "complete"})
            if not self.win.is_private:
                self.store.visit(self.address, self.view.get_title())
            self.run_js(pages.READER_JS % "false", self._reader_known)
            if self.resume and self.resume[0] == self.address and self.resume[1]:
                self.run_js("scrollTo(0, %d)" % self.resume[1], lambda _: None)
            self.resume = None
            GLib.timeout_add(400, self.capture)
        self.win.sync(self)

    def _show_error(self, uri, title, body, action=""):
        self.error_for = uri
        self._own_load = True
        self.address = uri
        self.title = title
        self.view.load_alternate_html(pages.message(title, body, action), uri, None)
        return True

    def _on_failed(self, _view, _event, uri, error):
        # Cancelled loads, downloads and handed-off links are not failures.
        if (error.matches(WebKit.network_error_quark(), WebKit.NetworkError.CANCELLED)
                or error.domain == "WebKitPolicyError"
                or error.domain == "WebKitMediaError"):
            return False
        host = host_of(uri) or uri
        if error.domain == "g-resolver-error-quark":
            return self._show_error(uri, "Can’t Find the Server",
                                    f"Meridian can’t open the page because the server “{host}” can’t be found.")
        return self._show_error(uri, "Can’t Open the Page",
                                f"Meridian can’t open “{host}”. {error.message}")

    def _on_tls(self, _view, uri, cert, _errors):
        self.bad_cert = (uri, cert)
        return self._show_error(
            uri, "This Connection Is Not Private",
            f"This website may be impersonating “{host_of(uri)}” to steal your personal or "
            "financial information. You should go back to the previous page.",
            '<p><a href="meridian:proceed">Visit this website anyway</a></p>')

    def _on_crash(self, _view, reason):
        if self.closed or reason == WebKit.WebProcessTerminationReason.TERMINATED_BY_API:
            return
        self.end_pip()
        self._set_media(None)
        self._show_error(self.address, "This Page Stopped Working",
                         "The page’s process ended unexpectedly. Reload to try again.")

    def _on_create(self, _view, action):
        tab = self.win.new_tab(related=self.view, after=self)
        return tab.view

    # -- navigation decisions -------------------------------------------------
    def _on_policy(self, _view, decision, kind):
        P = WebKit.PolicyDecisionType
        if kind == P.NAVIGATION_ACTION:
            method = decision.get_navigation_action().get_request().get_http_method()
            self._sending = method not in (None, "GET")
        if kind == P.RESPONSE:
            headers = decision.get_response().get_http_headers()
            placement = (headers and headers.get_one("Content-Disposition")) or ""
            if (placement.strip().lower().startswith("attachment")
                    or decision.is_main_frame_main_resource() and not decision.is_mime_type_supported()):
                decision.download()
                return True
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        scheme = (GLib.uri_parse_scheme(uri) or "").lower()
        if uri == "meridian:proceed":
            decision.ignore()
            # Only our own certificate page may trigger this.
            if self.error_for and self.bad_cert and self.bad_cert[0] == self.error_for:
                url, cert = self.bad_cert
                self.win.session.allow_tls_certificate_for_host(
                    cert, GLib.Uri.parse(url, GLib.UriFlags.NONE).get_host())
                self.bad_cert = None
                self.load(url)
            return True
        if scheme == EXTENSION:
            N = WebKit.NavigationType
            if (action.get_navigation_type() in (N.RELOAD, N.BACK_FORWARD)
                    or self.app.extensions.may_open(uri, self)):
                return False
            decision.ignore()
            return True
        if scheme not in WEB_SCHEMES:
            decision.ignore()
            if action.is_user_gesture():
                self._open_external(uri, scheme)
            return True
        if action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED:
            mods = action.get_modifiers()
            if action.get_mouse_button() == 2 or mods & Gdk.ModifierType.CONTROL_MASK:
                decision.ignore()
                self.win.new_tab(uri, after=self, select=bool(mods & Gdk.ModifierType.SHIFT_MASK))
                return True
        return False

    def _open_external(self, uri, scheme):
        def done(dlg, res):
            try:
                if dlg.choose_finish(res) == 1:
                    Gtk.UriLauncher.new(uri).launch(self.win, None, None)
            except GLib.Error:
                pass
        dlg = Gtk.AlertDialog(message="Open this link in another app?",
                              detail=f"“{host_of(self.address)}” wants to open a “{scheme}” link.",
                              buttons=["Cancel", "Open"], cancel_button=0, default_button=1)
        dlg.choose(self.win, None, done)

    def _on_permission(self, _view, req):
        if isinstance(req, WebKit.PointerLockPermissionRequest):
            req.allow()
            return True
        what = "use a protected feature"
        if isinstance(req, WebKit.GeolocationPermissionRequest):
            what = "use your location"
        elif isinstance(req, WebKit.NotificationPermissionRequest):
            what = "send you notifications"
        elif isinstance(req, WebKit.UserMediaPermissionRequest):
            kinds = []
            if WebKit.user_media_permission_is_for_video_device(req):
                kinds.append("camera")
            if WebKit.user_media_permission_is_for_audio_device(req):
                kinds.append("microphone")
            what = "use your " + " and ".join(kinds) if kinds else "share your screen"
        elif isinstance(req, WebKit.WebsiteDataAccessPermissionRequest):
            what = f"let {req.get_requesting_domain()} use its cookies here"
        elif isinstance(req, WebKit.ClipboardPermissionRequest):
            what = "read your clipboard"
        elif isinstance(req, WebKit.MediaKeySystemPermissionRequest):
            what = "play protected media"

        def done(dlg, res):
            try:
                ok = dlg.choose_finish(res) == 1
            except GLib.Error:
                ok = False
            req.allow() if ok else req.deny()
        dlg = Gtk.AlertDialog(message=f"“{host_of(self.address) or 'This page'}” would like to {what}.",
                              buttons=["Don’t Allow", "Allow"], cancel_button=0, default_button=0)
        dlg.choose(self.win, None, done)
        return True

    def _on_context_menu(self, _view, menu, hit):
        self._menu_actions = []
        if not self.win.is_private:
            self.app.extensions.context_items(self, hit, menu)
        if not hit.context_is_link():
            return False
        uri, text = hit.get_link_uri(), hit.get_link_label()
        for item in menu.get_items():
            if item.get_stock_action() == WebKit.ContextMenuAction.OPEN_LINK_IN_NEW_WINDOW:
                menu.remove(item)

        def add(pos, name, title, fn):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda *_: fn())
            self._menu_actions.append(act)
            menu.insert(WebKit.ContextMenuItem.new_from_gaction(act, title, None), pos)
        add(1, "link-tab", "Open Link in New Tab", lambda: self.win.new_tab(uri, after=self, select=False))
        add(2, "link-window", "Open Link in New Window",
            lambda: self.app.new_window(private=self.win.is_private, uris=[uri]))
        add(3, "link-later", "Add Link to Reading List", lambda: self.store.add("reading", uri, text))
        return False

    def _on_hover(self, _view, hit, _mods):
        self.win.show_status(hit.get_link_uri() if hit.context_is_link() else "")

    # -- media ----------------------------------------------------------------
    def _on_media(self, _manager, value):
        self._set_media(media.parse(value))

    def _on_edited(self, _manager, value):
        engine.keep(value)
        self.edited = True

    def _on_login_field(self, _manager, value):
        if not self.closed:
            self.win.login_offer.field(self, json.loads(engine.text(value)))

    def _set_media(self, info):
        if self.closed or info is None and self.media is None:
            return
        if info == "pip-over":
            self.end_pip()
            return
        started = info and not info["paused"] and (not self.media or self.media["paused"])
        self.media = info
        if started:
            Tab.media_count += 1
            self.media_order = Tab.media_count
        self.win.media.sync()
        self.win.sync_media(self)
        if self.pip:
            self.pip.update()

    def media_command(self, name, value=0):
        self.view.evaluate_javascript(
            f"window.meridianMedia && window.meridianMedia({json.dumps(name)}, {float(value)})",
            -1, media.WORLD, None, None, None)
        if name == "dismiss":
            self._set_media(None)

    # -- Picture in Picture ------------------------------------------------------
    def toggle_pip(self):
        if self.pip:
            self.end_pip()
        elif self.address and not self.pending and not self.win.in_page_fullscreen:
            self.run_js("window.meridianPip ? window.meridianPip(true) : ''", self._start_pip)

    def _start_pip(self, ratio):
        if self.pip:
            return
        if not ratio:
            self.win.toast("No video found on this page")
            return
        self.leave_reader()
        width = self.view.get_width()
        self.holder.remove(self.view)
        self.pip = pip.PipWindow(self, max(.2, min(float(ratio), 5)))
        self.pip.shrunk.full = max(width, 640)
        self.holder.append(pip.note(self))
        self.pip.present()
        self.win.media.sync()
        self.win.sync(self)

    def end_pip(self, pause=False):
        if not self.pip:
            return
        window, self.pip = self.pip, None
        window.drop()
        self.holder.remove(self.holder.get_first_child())
        self.holder.append(self.view)
        if pause:
            self.media_command("pause")
        self.run_js("window.meridianPip && window.meridianPip(false); ''", lambda _: None)
        self.win.media.sync()
        self.win.sync(self)

    # -- reader, snapshots, scripts -------------------------------------------
    def run_js(self, script, done):
        def finish(view, res):
            try:
                value = view.evaluate_javascript_finish(res)
            except GLib.Error:
                return
            if not self.closed:
                done(engine.text(value))
        if self.closed:
            return
        # An isolated world, so pages cannot interfere with these scripts.
        self.view.evaluate_javascript(script, -1, "meridian", None, None, finish)

    def _reader_known(self, answer):
        self.can_read = answer == "true"
        self.win.sync(self)

    @property
    def reading(self):
        return self.stack.get_visible_child_name() == "reader"

    def toggle_reader(self):
        if self.reading:
            self.leave_reader()
            self.win.sync(self)
        elif self.can_read:
            self.run_js(pages.READER_JS % "true", self._show_reader)

    def _show_reader(self, text):
        if not text:
            return
        if not self.reader:
            self.reader = WebKit.WebView(
                settings=WebKit.Settings(enable_javascript=False, enable_smooth_scrolling=True),
                network_session=self.win.session)
            self.reader.connect("decide-policy", self._reader_policy)
            self.stack.add_named(self.reader, "reader")
        self.reader.set_zoom_level(self.zoom)
        self.reader.load_html(pages.reader(json.loads(text)), self.address)
        self.stack.set_visible_child_name("reader")
        self.win.sync(self)

    def _reader_policy(self, _view, decision, kind):
        if kind == WebKit.PolicyDecisionType.RESPONSE:
            return False
        action = decision.get_navigation_action()
        if action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED:
            uri = action.get_request().get_uri()
            if uri.startswith(self.address.split("#")[0] + "#"):
                return False
            decision.ignore()
            if uri.startswith(("http://", "https://")):
                self.load(uri)
            return True
        return False

    def leave_reader(self):
        self.stack.set_visible_child_name("web")

    def capture(self, done=None):
        """Remember what the page looks like, for the tab overview."""
        def finish(view, res):
            try:
                self.thumb = view.get_snapshot_finish(res)
            except GLib.Error:
                pass
            if done:
                done()
        if not self.closed and self.address and not self.pip and self.view.get_mapped():
            self.view.get_snapshot(WebKit.SnapshotRegion.VISIBLE, WebKit.SnapshotOptions.NONE,
                                   None, finish)
        elif done:
            done()
        return False

    def dispose(self):
        self.end_pip()
        self.closed = True
        if any(t.family == self.family and not t.pending for w in self.app.windows for t in w.tabs if t is not self):
            # Ending the process could end the page that opened this one, as when
            # a sign-in window closes itself. This closes just the page,
            # but not from within its own "close" signal.
            self.view.set_is_muted(True)
            self.holder.remove(self.view)
            GLib.idle_add(lambda: self.view.run_dispose())
        else:
            self.view.terminate_web_process()


def decode_webp(path, limit=100_000_000, size=640):
    """GdkPixbuf often has no WebP support, but WebKitGTK always brings libwebp."""
    try:
        lib = ctypes.CDLL("libwebp.so.7")
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    lib.WebPDecodeRGBA.restype = ctypes.c_void_p
    lib.WebPFree.argtypes = [ctypes.c_void_p]
    w, h, n = ctypes.c_int(), ctypes.c_int(), ctypes.c_size_t(len(data))
    if not lib.WebPGetInfo(data, n, ctypes.byref(w), ctypes.byref(h)) or w.value * h.value > limit:
        return None
    ptr = lib.WebPDecodeRGBA(data, n, ctypes.byref(w), ctypes.byref(h))
    if not ptr:
        return None
    w, h = w.value, h.value
    pixels = GLib.Bytes.new(ctypes.string_at(ptr, w * h * 4))
    lib.WebPFree(ptr)
    pix = GdkPixbuf.Pixbuf.new_from_bytes(pixels, GdkPixbuf.Colorspace.RGB, True, 8, w, h, w * 4)
    scale = min(1, size / max(w, h))
    return pix.scale_simple(max(1, int(w * scale)), max(1, int(h * scale)), GdkPixbuf.InterpType.BILINEAR)


class Download:
    """A file being fetched. Windows show it in their downloads panel."""

    def __init__(self, app, session, item):
        self.app, self.session, self.item = app, session, item
        self.path, self.name, self.reason = None, "Download", ""
        self.preview = None          # texture, once an image has finished
        self.state = "active"        # active | done | cancelled | failed
        item.connect("decide-destination", self._destination)
        item.connect("notify::estimated-progress", lambda *_: app.downloads_changed(self))
        item.connect("failed", self._failed)
        item.connect("finished", self._finished)

    def _destination(self, _item, suggested):
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or GLib.get_home_dir()
        os.makedirs(folder, exist_ok=True)
        name = os.path.basename(suggested.replace("\\", "/")).lstrip(".") or "download"
        stem, ext = os.path.splitext(name)
        path, n = os.path.join(folder, name), 2
        while os.path.exists(path):
            path, n = os.path.join(folder, f"{stem} {n}{ext}"), n + 1
        self.path, self.name = path, os.path.basename(path)
        self.item.set_destination(path)
        self.app.downloads_changed(self)
        return True

    def _failed(self, _item, error):
        self.state = "cancelled" if error.matches(
            WebKit.download_error_quark(), WebKit.DownloadError.CANCELLED_BY_USER) else "failed"
        self.reason = error.message

    def _finished(self, *_):
        if self.state == "active":
            self.state = "done"
            self._load_preview()
            self.app.extension_ui.downloaded(self.path)
        self.app.downloads_changed(self)

    def _load_preview(self):
        """Decode images in the background; anything unreadable keeps its badge."""
        kind, _sure = Gio.content_type_guess(self.path, None)
        if not (kind or "").startswith("image/"):
            return

        def ready(pix):
            if pix:
                self.preview = Gdk.Texture.new_for_pixbuf(pix)
                self.app.downloads_changed(self)
            return False
        if kind == "image/webp":
            threading.Thread(target=lambda: GLib.idle_add(ready, decode_webp(self.path)), daemon=True).start()
            return
        _fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(self.path)
        if w * h > 100_000_000:      # would take too much memory just for a preview
            return

        def decoded(_src, res):
            try:
                pix = GdkPixbuf.Pixbuf.new_from_stream_finish(res)
            except GLib.Error:
                return
            ready(pix.apply_embedded_orientation() or pix)
        try:
            stream = Gio.File.new_for_path(self.path).read(None)
        except GLib.Error:
            return
        GdkPixbuf.Pixbuf.new_from_stream_at_scale_async(stream, 640, 640, True, None, decoded)

    @property
    def fraction(self):
        return self.item.get_estimated_progress()

    def describe(self):
        got = GLib.format_size(self.item.get_received_data_length())
        if self.state == "active":
            res = self.item.get_response()
            total = res.get_content_length() if res else 0
            return f"{got} of {GLib.format_size(total)}" if total else got
        if self.state == "done":
            return got if os.path.exists(self.path or "") else "Moved or deleted"
        return "Cancelled" if self.state == "cancelled" else f"Failed: {self.reason}"

    def _launcher(self):
        return Gtk.FileLauncher.new(Gio.File.new_for_path(self.path))

    def open(self, win):
        if self.state == "done" and os.path.exists(self.path):
            self._launcher().launch(win, None, None)

    def reveal(self, win):
        self._launcher().open_containing_folder(win, None, None)

    def retry(self):
        self.app.downloads.remove(self)
        self.session.download_uri(self.item.get_request().get_uri())


class DownloadRow(Gtk.Box):
    """One download inside the floating panel."""
    __gtype_name__ = "MeridianDownloadRow"

    def __init__(self, win, d):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["dl"])
        self.d = d
        self.badge = label(css=("dlbadge",), xalign=.5, ellipsize=False, valign=Gtk.Align.CENTER)
        self.badge.set_size_request(40, 40)
        self.thumb = self._picture(40, 40)
        self.large = self._picture(-1, 150)
        self.name = label(max_width_chars=22)
        self.bar = Gtk.ProgressBar()
        self.info = label(css=("dim", "small"), max_width_chars=26)
        text = box(self.name, self.bar, self.info, vertical=True, spacing=3, hexpand=True,
                   valign=Gtk.Align.CENTER)
        self.stop = icon_button("close", "Cancel download", d.item.cancel, size=12, weight=2)
        self.show_ = icon_button("folder", "Show in folder", lambda: d.reveal(win), size=16)
        self.again = icon_button("reload", "Try again", d.retry, size=15)
        self.append(self.large)
        self.append(box(self.badge, self.thumb, text, self.stop, self.show_, self.again, spacing=10))
        for w in (self.badge, self.thumb, self.large, text):
            click = Gtk.GestureClick()
            click.connect("released", lambda *_: d.open(win))
            w.add_controller(click)
        self.update()

    @staticmethod
    def _picture(width, height):
        # In an overlay, so the image's own size cannot stretch the panel.
        frame = Gtk.Overlay(child=box(), css_classes=["dlimage"], overflow=Gtk.Overflow.HIDDEN,
                            valign=Gtk.Align.CENTER)
        frame.set_size_request(width, height)
        frame.pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        frame.add_overlay(frame.pic)
        return frame

    def update(self, newest=False):
        d = self.d
        for frame, on in ((self.large, newest), (self.thumb, not newest)):
            frame.set_visible(bool(d.preview) and on)
            frame.pic.set_paintable(d.preview)
        self.badge.set_visible(not d.preview)
        self.name.set_label(d.name)
        self.set_tooltip_text(d.name)
        self.badge.set_label(os.path.splitext(d.name)[1][1:5].upper() or "FILE")
        self.info.set_label(d.describe())
        self.bar.set_visible(d.state == "active")
        self.bar.set_fraction(d.fraction)
        self.stop.set_visible(d.state == "active")
        self.show_.set_visible(d.state == "done")
        self.again.set_visible(d.state in ("failed", "cancelled"))
