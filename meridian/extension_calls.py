"""Answers to the extension API: every call_* method is one browser.* function.
`c` is the frame that asked, `c.ext` its extension."""
import base64
import json
import platform
import re
import time

from gi.repository import Gdk, Gio, GLib, Gtk, WebKit

from . import APP_NAME, engine, native


def extensions():
    from . import extensions as module
    return module


def reject(text):
    raise extensions().ApiError(text)


def as_list(v):
    return v if isinstance(v, list) else [] if v is None else [v]


class Calls:
    # -- messages ----------------------------------------------------------------
    def call_send(self, c, message=None, tab_id=None, frame=None):
        x, later = c.ext, extensions().Later()
        if tab_id is not None:
            if not c.page:
                reject("Only extension pages can message tabs.")
            self._tab(tab_id)
            to = [o for o in x.contexts.values() if not o.page and o.tab and o.tab.id == tab_id
                  and (frame is None or o.frame == frame)]
        else:
            to = [o for o in x.contexts.values() if o.page and o is not c]
        mid, sender = next(self._mid), c.sender()

        def deliver(receivers):
            if not receivers:
                later.fail(extensions().NO_RECEIVER)
                return
            x.mail[mid] = {"left": {o.id for o in receivers}, "later": later, "heard": False}
            for o in receivers:
                o.push("message", {"mid": mid, "msg": message, "sender": sender})
        if tab_id is None and x.background and not x.bg_ready and x.view is not c.view:
            x.waiting.append(lambda _bg: deliver([o for o in x.contexts.values() if o.page and o is not c]))
        else:
            deliver(to)
        return later

    def call_reply(self, c, mid, how, value=None):
        self.answer(c.ext, mid, c.id, how, value)

    def call_bye(self, c):
        c.close()

    def call_port_open(self, c, pid, name="", tab_id=None, frame=None):
        x, sender = c.ext, c.sender()

        def deliver(*_):
            if tab_id is None:
                to = [o for o in x.contexts.values() if o.page and o is not c]
            else:
                to = [o for o in x.contexts.values() if not o.page and o.tab and o.tab.id == tab_id
                      and (frame is None or o.frame == frame)]
            if c.id not in x.contexts:
                return
            if not to:
                c.push("port.closed", {"pid": pid, "error": extensions().NO_RECEIVER})
                return
            port = x.ports[pid] = {"a": c.id, "b": {o.id for o in to}, "used": False}
            for o in to:
                o.push("port.open", {"pid": pid, "name": name, "sender": sender})
            for m in early:
                self.call_port_post(c, pid, m)
            return port
        early = []
        if tab_id is not None and not c.page:
            reject("Only extension pages can connect to tabs.")
        if tab_id is None and x.background and not x.bg_ready and x.view is not c.view:
            x.ports[pid] = {"a": c.id, "b": set(), "used": False, "early": early}
            x.waiting.append(deliver)
        else:
            deliver()

    def call_port_post(self, c, pid, message=None):
        owner, program = c.ext.programs.get(pid, (None, None))
        if program:
            if owner == c.id:
                program.send(message)
            return
        port = c.ext.ports.get(pid)
        if not port:
            return
        if "early" in port:
            port["early"].append(message)
            return
        if port["a"] != c.id and c.id not in port["b"]:
            return
        port["used"] = port["used"] or port["a"] != c.id
        for o in port["b"] if port["a"] == c.id else [port["a"]]:
            if o in c.ext.contexts:
                c.ext.contexts[o].push("port.message", {"pid": pid, "msg": message})

    # -- helper programs
    def _program(self, c, pid, name, on_message, on_exit):
        x = c.ext
        if "nativeMessaging" not in x.permissions:
            reject("The nativeMessaging permission is missing.")
        try:
            program = native.Program(name, x.id, on_message, on_exit)
        except LookupError as e:
            reject(str(e.args[0]))
        x.programs[pid] = c.id, program
        return program

    def call_runtime_connectNative(self, c, pid, name=None):
        x = c.ext

        def ended(error):
            if x.programs.pop(pid, None):
                c.push("port.closed", {"pid": pid, "error": error})
        try:
            self._program(c, pid, name, lambda m: c.push("port.message", {"pid": pid, "msg": m}), ended)
        except extensions().ApiError as e:
            c.push("port.closed", {"pid": pid, "error": str(e)})

    def call_runtime_sendNativeMessage(self, c, name=None, message=None):
        x, later = c.ext, extensions().Later()
        pid = f"once{next(x.counter)}"

        def answered(value):
            x.programs.pop(pid, None)
            program.close()
            later.set(value)

        def ended(error):
            x.programs.pop(pid, None)
            later.fail(error)
        program = self._program(c, pid, name, answered, ended)
        # Not tied to the frame: a popup may ask for something and close.
        x.programs[pid] = None, program
        program.send(message)
        return later

    def call_port_close(self, c, pid):
        owner, program = c.ext.programs.get(pid, (None, None))
        if program:
            if owner == c.id:
                del c.ext.programs[pid]
                program.close()
            return
        self.close_port(c.ext, pid, c.id)

    # -- storage -----------------------------------------------------------------
    def _area(self, c, name):
        if name == "managed":
            return {}
        if name not in ("local", "sync", "session"):
            reject("Unknown storage area.")
        if name == "session" and not c.page and not c.ext.session_open:
            reject("Access to storage is not allowed from this context.")
        return c.ext.data[name]

    def call_storage_get(self, c, name, keys=None):
        a = self._area(c, name)
        if keys is None:
            return dict(a)
        if isinstance(keys, dict):
            return {k: a.get(k, v) for k, v in keys.items()}
        return {k: a[k] for k in as_list(keys) if k in a}

    def call_storage_getKeys(self, c, name):
        return list(self._area(c, name))

    def call_storage_getBytesInUse(self, c, name, keys=None):
        a = self._area(c, name)
        return sum(len(k) + len(json.dumps(v)) for k, v in a.items() if keys is None or k in as_list(keys))

    def _stored(self, c, name, changes):
        if not changes:
            return
        x = c.ext
        everyone = name != "session" or x.session_open
        x.emit("storage.onChanged", changes, name, content=everyone)
        x.emit(f"storage.{name}", changes, content=everyone)
        if name != "session":
            x.save()

    def call_storage_set(self, c, name, items=None):
        a, changes = self._area(c, name), {}
        if name == "managed":
            reject("Managed storage is read-only.")
        for k, v in (items or {}).items():
            if k not in a or a[k] != v:
                changes[k] = {"newValue": v, **({"oldValue": a[k]} if k in a else {})}
                a[k] = v
        self._stored(c, name, changes)

    def call_storage_remove(self, c, name, keys=None):
        a = self._area(c, name)
        self._stored(c, name, {k: {"oldValue": a.pop(k)} for k in as_list(keys) if k in a})

    def call_storage_clear(self, c, name):
        self.call_storage_remove(c, name, list(self._area(c, name)))

    def call_storage_setAccessLevel(self, c, _name, d=None):
        if c.page:
            c.ext.session_open = (d or {}).get("accessLevel") == "TRUSTED_AND_UNTRUSTED_CONTEXTS"

    # -- runtime -----------------------------------------------------------------
    def call_runtime_getPlatformInfo(self, _c):
        arch = {"x86_64": "x86-64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
        return {"os": "linux", "arch": arch, "nacl_arch": arch}

    def call_runtime_getBrowserInfo(self, _c):
        return {"name": APP_NAME, "vendor": APP_NAME, "version": "1.0", "buildID": "1"}

    def call_runtime_openOptionsPage(self, c):
        self.open_options(c.ext)

    def call_runtime_setUninstallURL(self, _c, *_):
        return None

    def call_runtime_getContexts(self, c, _filter=None):
        return [{"contextId": o.id, "contextType": "BACKGROUND" if o.background else "TAB" if o.tab else "POPUP",
                 "documentUrl": o.url, "tabId": o.tab.id if o.tab else -1, "windowId": -1, "frameId": o.frame, "incognito": False}
                for o in c.ext.contexts.values() if o.page]

    def call_runtime_reload(self, c):
        x = c.ext

        def again():
            self.set_enabled(x, False)
            self.set_enabled(x, True)
            return False
        GLib.idle_add(again)

    def call_management_getSelf(self, c):
        x = c.ext
        return {"id": x.id, "name": x.name, "version": x.version, "enabled": True, "type": "extension", "installType": "normal",
                "permissions": sorted(x.permissions), "hostPermissions": sorted(x.hosts), "mayDisable": True}

    def call_management_uninstallSelf(self, c, *_):
        GLib.idle_add(lambda: self.remove(c.ext) and False)

    # -- tabs and windows ----------------------------------------------------------
    def _tab(self, tab_id=None, c=None):
        if tab_id is None:
            w = self._window(c=c)
            return w.active
        t = next((t for t in self.tabs() if t.id == tab_id), None)
        return t or reject(f"No tab with id: {tab_id}.")

    def _window(self, wid=None, c=None):
        ws = [w for w in self.app.windows if not w.is_private]
        if wid in (None, -2):
            if c and c.tab:
                return c.tab.win
            active = self.app.get_active_window()
            return active if active in ws else ws[-1] if ws else reject("No window.")
        return next((w for w in ws if w.get_id() == wid), None) or reject(f"No window with id: {wid}.")

    def sees(self, x, tab):
        return "tabs" in x.permissions or tab.address.startswith(x.base) or x.can_reach(tab)

    def tab_info(self, x, t):
        w = t.win
        d = {"id": t.id, "index": w.tabs.index(t) if t in w.tabs else -1, "windowId": w.get_id(), "active": t is w.active,
             "highlighted": t is w.active, "selected": t is w.active, "pinned": bool(t.pin), "incognito": False,
             "status": "loading" if t.view.is_loading() else "complete", "discarded": bool(t.pending), "autoDiscardable": True,
             "audible": t.view.is_playing_audio(), "mutedInfo": {"muted": t.view.get_is_muted()}, "groupId": -1,
             "width": t.view.get_width(), "height": t.view.get_height(), "hidden": False, "lastAccessed": time.time() * 1000}
        if self.sees(x, t):
            d.update(url=t.address or "about:blank", title=t.label())
        return d

    def window_info(self, x, w, d=None):
        return {"id": w.get_id(), "focused": w.is_active(), "incognito": False, "type": "normal", "alwaysOnTop": False,
                "state": "fullscreen" if w.is_fullscreen() else "maximized" if w.is_maximized() else "normal",
                "width": w.get_width(), "height": w.get_height(), "top": 0, "left": 0,
                **({"tabs": [self.tab_info(x, t) for t in w.tabs]} if (d or {}).get("populate") else {})}

    def call_tabs_query(self, c, q=None):
        q, out = q or {}, []
        current = self._window(c=c) if any(not w.is_private for w in self.app.windows) else None
        for t in self.tabs():
            i = self.tab_info(c.ext, t)
            if any(k in q and q[k] is not None and bool(i[k]) != q[k] for k in
                   ("active", "highlighted", "pinned", "audible", "discarded", "hidden")):
                continue
            if q.get("status") and i["status"] != q["status"] or q.get("index") is not None and i["index"] != q["index"]:
                continue
            if q.get("windowId") not in (None, -2) and t.win.get_id() != q["windowId"]:
                continue
            if (q.get("currentWindow") or q.get("lastFocusedWindow") or q.get("windowId") == -2) and t.win is not current:
                continue
            if q.get("currentWindow") is False and t.win is current:
                continue
            if q.get("muted") is not None and i["mutedInfo"]["muted"] != q["muted"]:
                continue
            if q.get("url") and not extensions().matches(as_list(q["url"]), i.get("url")):
                continue
            if q.get("title") and not re.fullmatch(".*".join(map(re.escape, q["title"].split("*"))), i.get("title", "")):
                continue
            out.append(i)
        return out

    def call_tabs_get(self, c, tab_id):
        return self.tab_info(c.ext, self._tab(tab_id))

    def call_tabs_getCurrent(self, c):
        return self.tab_info(c.ext, c.tab) if c.tab else None

    def _address(self, c, url):
        """Extensions open web pages and their own pages, nothing local."""
        if "://" not in url and not url.startswith(("about:", "data:", "javascript:")):
            url = c.ext.base + url.lstrip("/")
        if not url.startswith(("http://", "https://", c.ext.base, "about:blank")):
            reject(f"Illegal URL: {url}")
        return url

    def call_tabs_create(self, c, d=None):
        d = d or {}
        url = self._address(c, d["url"]) if d.get("url") else None
        if self.popover and d.get("active") is not False:
            self.popover.popdown()
        t = self._window(d.get("windowId"), c).new_tab(url, select=d.get("active") is not False)
        if d.get("index") is not None:
            t.win.move_tab(t, d["index"])
        return self.tab_info(c.ext, t)

    def call_tabs_update(self, c, *a):
        tab_id, d = a if len(a) > 1 else (None, a[0]) if a and isinstance(a[0], dict) else (*a, {})
        t = self._tab(tab_id, c)
        if d.get("url"):
            t.load(self._address(c, d["url"]))
        if d.get("active") or d.get("highlighted"):
            t.win.select(t)
        if d.get("muted") is not None:
            t.view.set_is_muted(d["muted"])
        if d.get("pinned"):
            t.win.pin(t)
        return self.tab_info(c.ext, t)

    def call_tabs_remove(self, _c, ids):
        for i in as_list(ids):
            t = self._tab(i)
            t.win.close_tab(t)

    def call_tabs_reload(self, c, *a):
        d = next((v for v in a if isinstance(v, dict)), {})
        self._tab(next((v for v in a if isinstance(v, int)), None), c).reload(hard=bool(d.get("bypassCache")))

    def call_tabs_duplicate(self, c, tab_id, *_):
        t = self._tab(tab_id)
        return self.tab_info(c.ext, t.win.new_tab(t.address or None, after=t))

    def call_tabs_goBack(self, c, tab_id=None):
        self._tab(tab_id, c).view.go_back()

    def call_tabs_goForward(self, c, tab_id=None):
        self._tab(tab_id, c).view.go_forward()

    def call_tabs_getZoom(self, c, tab_id=None):
        return self._tab(tab_id, c).zoom

    def call_tabs_setZoom(self, c, *a):
        t = self._tab(a[0] if len(a) > 1 else None, c)
        t.zoom = max(.25, min(float(a[-1]) or 1, 5))
        t.view.set_zoom_level(t.zoom)

    def call_tabs_captureVisibleTab(self, c, *a):
        d = next((v for v in a if isinstance(v, dict)), {})
        t, later = self._window(next((v for v in a if isinstance(v, int)), None), c).active, extensions().Later()
        if not c.ext.can_reach(t):
            reject("The extension does not have access to this page.")

        def done(view, res):
            try:
                tex = view.get_snapshot_finish(res)
            except GLib.Error as e:
                later.fail(e.message)
                return
            raw, kind = tex.save_to_png_bytes().get_data(), "png"
            if d.get("format") == "jpeg":
                pix = Gdk.pixbuf_get_from_texture(tex)
                ok, data = pix.save_to_bufferv("jpeg", ["quality"], [str(int(d.get("quality", 92)))])
                raw, kind = (data, "jpeg") if ok else (raw, kind)
            later.set(f"data:image/{kind};base64," + base64.b64encode(raw).decode())
        t.view.get_snapshot(WebKit.SnapshotRegion.VISIBLE, WebKit.SnapshotOptions.NONE, None, done)
        return later

    def call_windows_get(self, c, wid, d=None):
        return self.window_info(c.ext, self._window(wid, c), d)

    def call_windows_getCurrent(self, c, d=None):
        return self.window_info(c.ext, self._window(c=c), d)

    call_windows_getLastFocused = call_windows_getCurrent

    def call_windows_getAll(self, c, d=None):
        return [self.window_info(c.ext, w, d) for w in self.app.windows if not w.is_private]

    def call_windows_create(self, c, d=None):
        d = d or {}
        if d.get("incognito"):
            reject("Extensions do not run in private windows.")
        w = self.app.new_window(uris=[self._address(c, u) for u in as_list(d.get("url"))])
        if d.get("width") and d.get("height"):
            w.set_default_size(max(480, int(d["width"])), max(360, int(d["height"])))
        return self.window_info(c.ext, w, {"populate": True})

    def call_windows_update(self, c, wid, d=None):
        w = self._window(wid, c)
        if (d or {}).get("focused"):
            w.present()
        return self.window_info(c.ext, w)

    def call_windows_remove(self, c, wid):
        self._window(wid, c).close()

    # -- scripts and styles in pages --------------------------------------------------
    def _target(self, c, d):
        target = d.get("target") or {}
        t = self._tab(target.get("tabId"), c)
        if not c.ext.can_reach(t):
            reject("Cannot access contents of the page. Extension manifest must request permission to access the respective host.")
        frames = target.get("frameIds")
        rest = [o for o in c.ext.contexts.values() if not o.page and o.tab is t and not o.top
                and (target.get("allFrames") or frames and o.frame in frames)]
        return t, rest, not frames or 0 in frames

    def call_scripting_executeScript(self, c, d):
        x = c.ext
        t, rest, top = self._target(c, d)
        world = None if d.get("world") == "MAIN" else x.world
        if d.get("func"):
            args = ",".join(json.dumps(a) for a in d.get("args") or [])
            code = f"({d['func']})({args})"
        elif d.get("code") is not None:
            code = d["code"]
        else:
            code = "\n;".join(x.text(f) for f in as_list(d.get("files")))
        if world:
            for o in rest:
                o.push("exec", {"source": code})
        if not top:
            return [{"frameId": o.frame, "result": None} for o in rest]
        later = extensions().Later()

        def finish(value):
            later.set([{"frameId": 0, "result": value}, *({"frameId": o.frame, "result": None} for o in rest)])

        def read(js):
            if js:
                engine.keep(js)
            text = js.to_json(0) if js and not js.is_undefined() else None
            try:
                return json.loads(text) if text else None
            except ValueError:
                return None

        def ran(view, res):
            try:
                finish(read(view.evaluate_javascript_finish(res)))
            except GLib.Error as e:
                later.fail(e.message)

        def ran_async(view, res):
            try:
                finish(read(view.call_async_javascript_function_finish(res)))
            except GLib.Error as e:
                later.fail(e.message)

        def go(*_):
            if d.get("func"):
                t.view.call_async_javascript_function(f"return await {code}", -1, None, world, None, None, ran_async)
            else:
                t.view.evaluate_javascript(code, -1, world, None, None, ran)
        if world:       # a page from before the extension was added has no API yet
            t.view.evaluate_javascript(x.api_source("content") + ";0", -1, world, None, None, go)
        else:
            go()
        return later

    def _css(self, c, d, on):
        x = c.ext
        t, rest, top = self._target(c, d)
        text = d["css"] if d.get("css") is not None else "\n".join(x.text(f) for f in as_list(d.get("files")))
        for o in rest:
            o.push("css", {"text": text, "on": on})
        if top:
            t.view.evaluate_javascript(f"{x.api_source('content')};globalThis.__meridianCSS && __meridianCSS({json.dumps(text)}, {json.dumps(on)});0",
                                       -1, x.world, None, None, None)

    def call_scripting_insertCSS(self, c, d):
        self._css(c, d, True)

    def call_scripting_removeCSS(self, c, d):
        self._css(c, d, False)

    def call_scripting_getRegisteredContentScripts(self, c, d=None):
        ids = (d or {}).get("ids")
        return [s for s in c.ext.data["scripts"] if ids is None or s["id"] in ids]

    def _scripts_changed(self, x):
        x.save()
        # Registrations tend to come in bursts, and each one touches every tab.
        if not getattr(self, "_refresh_due", 0):
            def go():
                self._refresh_due = 0
                self.refresh()
                return False
            self._refresh_due = GLib.timeout_add(30, go)

    def call_scripting_registerContentScripts(self, c, scripts):
        have = {s["id"] for s in c.ext.data["scripts"]}
        for s in scripts:
            if not s.get("id") or s["id"] in have:
                reject(f"Duplicate script ID “{s.get('id')}”")
        c.ext.data["scripts"] += scripts
        self._scripts_changed(c.ext)

    def call_scripting_updateContentScripts(self, c, scripts):
        by_id = {s["id"]: s for s in c.ext.data["scripts"]}
        for s in scripts:
            if s.get("id") not in by_id:
                reject(f"Script with ID “{s.get('id')}” does not exist")
            by_id[s["id"]].update(s)
        self._scripts_changed(c.ext)

    def call_scripting_unregisterContentScripts(self, c, d=None):
        ids = (d or {}).get("ids")
        c.ext.data["scripts"] = [s for s in c.ext.data["scripts"] if ids is not None and s["id"] not in ids]
        self._scripts_changed(c.ext)

    # -- toolbar button ----------------------------------------------------------------
    def _set(self, c, d, key, value):
        tab_id = (d or {}).get("tabId")
        store = c.ext.state if tab_id is None else c.ext.tab_state[self._tab(tab_id).id]
        if value is None:
            store.pop(key, None)
        else:
            store[key] = value
        self.changed()

    def _get(self, c, d, key, default):
        tab_id = (d or {}).get("tabId")
        return c.ext.prop(key, self._tab(tab_id) if tab_id is not None else None, default)

    def call_action_setTitle(self, c, d):
        self._set(c, d, "title", d.get("title"))

    def call_action_getTitle(self, c, d=None):
        return self._get(c, d, "title", c.ext.title())

    def call_action_setBadgeText(self, c, d):
        self._set(c, d, "badge", d.get("text"))

    def call_action_getBadgeText(self, c, d=None):
        return self._get(c, d, "badge", "")

    def call_action_setBadgeBackgroundColor(self, c, d):
        self._set(c, d, "color", d.get("color"))

    def call_action_getBadgeBackgroundColor(self, c, d=None):
        return self._get(c, d, "color", [0, 0, 0, 0])

    def call_action_setBadgeTextColor(self, _c, _d=None):
        return None

    def call_action_setPopup(self, c, d):
        self._set(c, d, "popup", d.get("popup"))

    def call_action_getPopup(self, c, d=None):
        p = self._get(c, d, "popup", c.ext.popup())
        return c.ext.base + p.replace(c.ext.base, "").lstrip("/") if p else ""

    def call_action_setIcon(self, c, d):
        path = d.get("path")
        folder = c.url.replace(c.ext.base, "").split("?")[0].rpartition("/")[0]

        def full(p):        # relative to the page that asked
            p = str(p).replace(c.ext.base, "/")
            return p if p.startswith("/") or c.ext.read(p) is not None else f"{folder}/{p}"
        if isinstance(path, dict):
            path = {k: full(v) for k, v in path.items()}
        self._set(c, d, "icon", d.get("data") or (path if isinstance(path, dict) else full(path) if path else None))

    def call_action_enable(self, c, tab_id=None):
        self._set(c, {"tabId": tab_id}, "enabled", True)

    def call_action_disable(self, c, tab_id=None):
        self._set(c, {"tabId": tab_id}, "enabled", False)

    def call_action_isEnabled(self, c, d=None):
        return self._get(c, d if isinstance(d, dict) else {"tabId": d}, "enabled", True)

    def call_action_getUserSettings(self, _c):
        return {"isOnToolbar": True}

    def call_action_openPopup(self, c, *_):
        self.click(c.ext, self._window(c=c))

    def call_popup_size(self, c, width, height):
        if self.popover and self.popover.view is c.view:
            self.popover.resize(int(width), int(height))

    # -- alarms ------------------------------------------------------------------------
    def call_alarms_create(self, c, *a):
        x = c.ext
        name, d = (a[0], a[1] if len(a) > 1 else {}) if a and isinstance(a[0], str) else ("", a[0] if a else {})
        self.call_alarms_clear(c, name)
        first = d.get("delayInMinutes", d.get("periodInMinutes", 0)) * 60
        if d.get("when"):
            first = d["when"] / 1000 - time.time()
        period = d.get("periodInMinutes")

        def schedule(seconds):
            seconds = max(seconds, .05)
            x.alarms[name] = {"source": GLib.timeout_add(min(int(seconds * 1000), 2**31 - 1), ring), "info": {
                "name": name, "scheduledTime": (time.time() + seconds) * 1000, **({"periodInMinutes": period} if period else {})}}

        def ring():
            info = x.alarms.pop(name)["info"]
            if period:
                schedule(max(period * 60, 1))
            x.emit("alarms.onAlarm", info)
            return False
        schedule(first)

    def call_alarms_get(self, c, name=""):
        a = c.ext.alarms.get(name)
        return a and a["info"]

    def call_alarms_getAll(self, c):
        return [a["info"] for a in c.ext.alarms.values()]

    def call_alarms_clear(self, c, name=""):
        a = c.ext.alarms.pop(name, None)
        if a:
            GLib.source_remove(a["source"])
        return bool(a)

    def call_alarms_clearAll(self, c):
        return all([self.call_alarms_clear(c, n) for n in list(c.ext.alarms)])

    # -- notifications -------------------------------------------------------------------
    def call_notifications_create(self, c, *a):
        x = c.ext
        nid, d = a if len(a) > 1 else (f"n{next(x.counter)}", a[0])
        n = Gio.Notification.new(str(d.get("title") or x.name))
        n.set_body(f"{d.get('message', '')}\n{x.name}".strip())
        n.set_default_action_and_target("app.extension-notification", GLib.Variant("(ss)", (x.key, nid)))
        self.app.send_notification(f"{x.key}-{nid}", n)
        return nid

    def call_notifications_update(self, c, nid, d=None):
        self.call_notifications_create(c, nid, d or {})
        return True

    def call_notifications_clear(self, c, nid):
        self.app.withdraw_notification(f"{c.ext.key}-{nid}")
        return True

    def call_notifications_getAll(self, _c):
        return {}

    # -- menus, commands, permissions -----------------------------------------------------
    def call_contextMenus_create(self, c, d):
        c.ext.menus[d["id"]] = d
        return d["id"]

    def call_contextMenus_update(self, c, mid, d):
        if mid not in c.ext.menus:
            reject(f"Cannot find menu item with id {mid}")
        c.ext.menus[mid].update(d)

    def call_contextMenus_remove(self, c, mid):
        c.ext.menus.pop(mid, None)
        for k in [k for k, d in c.ext.menus.items() if d.get("parentId") == mid]:
            self.call_contextMenus_remove(c, k)

    def call_contextMenus_removeAll(self, c):
        c.ext.menus.clear()

    def call_commands_getAll(self, c):
        return [{"name": n, "description": d.get("description", ""), "shortcut": d.get("shortcut", "")}
                for n, d in (c.ext.manifest.get("commands") or {}).items()]

    def _covers(self, x, d):
        ps, os = as_list((d or {}).get("permissions")), as_list((d or {}).get("origins"))
        wide = {"<all_urls>", "*://*/*"} & x.hosts
        return all(p in x.permissions for p in ps) and all(
            o in x.hosts or wide or extensions().matches(x.hosts, o.replace("*://", "https://").replace("*.", "x.").replace("*", "")) for o in os)

    def call_permissions_contains(self, c, d=None):
        return self._covers(c.ext, d)

    def call_permissions_getAll(self, c):
        return {"permissions": sorted(c.ext.permissions), "origins": sorted(c.ext.hosts)}

    def call_permissions_request(self, c, d=None):
        x, m, later = c.ext, c.ext.manifest, extensions().Later()
        if self._covers(x, d):
            return True
        want = [*as_list(d.get("permissions")), *as_list(d.get("origins"))]
        allowed = [*(m.get("optional_permissions") or []), *(m.get("optional_host_permissions") or [])]
        wide = {"<all_urls>", "*://*/*"} & set(allowed)
        for p in want:
            if p not in allowed and p not in x.permissions | x.hosts and not (
                    "://" in p and (wide or extensions().matches(allowed, p.replace("*://", "https://").replace("*.", "x.").replace("*", "")))):
                reject("Only permissions specified in the manifest may be requested.")

        def answered(dlg, res):
            try:
                ok = dlg.choose_finish(res) == 1
            except GLib.Error:
                ok = False
            if ok:
                x.entry["granted"] = sorted({*x.entry.get("granted", []), *want})
                x._grant(want)
                self._save_index()
                self.refresh()
                x.emit("permissions.onAdded", d)
            later.set(ok)
        text = "\n".join("• " + (extensions().EXPLAIN.get(p) or (f"Read and change {p}" if "://" in p or p == "<all_urls>" else p)) for p in want)
        Gtk.AlertDialog(message=f"“{x.name}” is asking for more access", detail=text, buttons=["Don’t Allow", "Allow"],
                        cancel_button=0, default_button=0).choose(self._window(c=c), None, answered)
        return later

    def call_permissions_remove(self, c, d=None):
        x, gone = c.ext, {*as_list((d or {}).get("permissions")), *as_list((d or {}).get("origins"))}
        granted = set(x.entry.get("granted", []))
        if not gone <= granted:
            return False
        x.entry["granted"] = sorted(granted - gone)
        x.permissions -= gone
        x.hosts -= gone
        self._save_index()
        x.emit("permissions.onRemoved", d)
        return True

    # -- navigation, downloads, library -----------------------------------------------------
    def call_webNavigation_getAllFrames(self, c, d):
        t = self._tab(d.get("tabId"))
        return [{"frameId": 0, "parentFrameId": -1, "url": t.address, "errorOccurred": False},
                *({"frameId": o.frame, "parentFrameId": 0, "url": o.url, "errorOccurred": False}
                  for o in c.ext.contexts.values() if o.tab is t and not o.page and not o.top)]

    def call_webNavigation_getFrame(self, c, d):
        return next((f for f in self.call_webNavigation_getAllFrames(c, d) if f["frameId"] == d.get("frameId", 0)), None)

    def call_downloads_download(self, c, d):
        if "downloads" not in c.ext.permissions or not d.get("url", "").startswith(("http://", "https://")):
            reject("Only web addresses can be downloaded.")
        self.app.session.download_uri(d["url"])
        return next(c.ext.counter)

    def _need(self, c, permission):
        if permission not in c.ext.permissions:
            reject(f"The “{permission}” permission is required.")

    def call_history_search(self, c, d):
        self._need(c, "history")
        return [{"id": str(i), "url": r[0], "title": r[1] or "", "lastVisitTime": r[3] * 1000, "visitCount": r[2]}
                for i, r in enumerate(self.store.history(d.get("text") or "", min(int(d.get("maxResults") or 100), 5000)))]

    def _marks(self):
        return [{"id": f"b{i}", "parentId": "1", "index": i, "type": "bookmark", "title": b["title"] or "", "url": b["url"]}
                for i, b in enumerate(self.store.data["bookmarks"])]

    def call_bookmarks_getTree(self, c):
        self._need(c, "bookmarks")
        return [{"id": "0", "title": "", "children": [{"id": "1", "parentId": "0", "title": "Bookmarks", "children": self._marks()}]}]

    def call_bookmarks_search(self, c, q):
        self._need(c, "bookmarks")
        q = q if isinstance(q, dict) else {"query": q}
        text = (q.get("query") or q.get("title") or "").lower()
        return [b for b in self._marks() if (not q.get("url") or b["url"] == q["url"]) and text in (b["title"] + b["url"]).lower()]

    def call_bookmarks_create(self, c, d):
        self._need(c, "bookmarks")
        self.store.add("bookmarks", d["url"], d.get("title") or d["url"])
        return next((b for b in self._marks() if b["url"] == d["url"]), None)

    def call_sessions_restore(self, c, *_):
        self._need(c, "sessions")
        self._window(c=c).reopen()

    def call_sessions_getRecentlyClosed(self, c, *_):
        self._need(c, "sessions")
        return [{"lastModified": 0, "tab": {"url": u, "title": t, "sessionId": str(i)}}
                for i, (u, t) in enumerate(reversed(self._window(c=c).closed_tabs))]

    def call_search_query(self, c, d):
        self._need(c, "search")
        url = self.store.search_url(d.get("text") or d.get("query") or "")
        where = d.get("disposition") or "CURRENT_TAB"
        if d.get("tabId") is not None or where == "CURRENT_TAB":
            self._tab(d.get("tabId"), c).load(url)
        else:
            self._window(c=c).new_tab(url)

    call_search_search = call_search_query

    # -- blocking rules ----------------------------------------------------------------------
    def _rules_built(self, c, answer=None):
        later = extensions().Later()
        c.ext.save()
        c.ext.build_rules(lambda error: later.fail(error) if error else later.set(answer))
        return later

    @staticmethod
    def _changed_rules(rules, d):
        gone = set((d or {}).get("removeRuleIds") or [])
        rules = [r for r in rules if r["id"] not in gone]
        have = {r["id"] for r in rules}
        for r in (d or {}).get("addRules") or []:
            if r["id"] in have:
                reject(f"Rule with id {r['id']} does not have a unique ID.")
            have.add(r["id"])
            rules.append(r)
        return rules

    def call_declarativeNetRequest_getDynamicRules(self, c, d=None):
        ids = (d or {}).get("ruleIds")
        return [r for r in c.ext.data["dynamic"] if ids is None or r["id"] in ids]

    def call_declarativeNetRequest_getSessionRules(self, c, d=None):
        ids = (d or {}).get("ruleIds")
        return [r for r in c.ext.session_rules if ids is None or r["id"] in ids]

    def call_declarativeNetRequest_updateDynamicRules(self, c, d=None):
        c.ext.data["dynamic"] = self._changed_rules(c.ext.data["dynamic"], d)
        return self._rules_built(c)

    def call_declarativeNetRequest_updateSessionRules(self, c, d=None):
        c.ext.session_rules = self._changed_rules(c.ext.session_rules, d)
        return self._rules_built(c)

    def call_declarativeNetRequest_getEnabledRulesets(self, c):
        return c.ext.rulesets()[1]

    def call_declarativeNetRequest_updateEnabledRulesets(self, c, d=None):
        listed, on = c.ext.rulesets()
        d, known = d or {}, {r["id"] for r in listed}
        add = d.get("enableRulesetIds") or []
        if not known >= set(add):
            reject("Invalid ruleset id.")
        c.ext.data["rulesets"] = sorted({*on, *add} - (set(d.get("disableRulesetIds") or []) - set(add)))
        return self._rules_built(c)

    def call_declarativeNetRequest_getAvailableStaticRuleCount(self, _c):
        return 100000

    def call_declarativeNetRequest_isRegexSupported(self, _c, d):
        from . import content_rules
        ok = content_rules.from_regex(d.get("regex", "")) is not None
        return {"isSupported": ok, **({} if ok else {"reason": "syntaxError"})}

    def call_declarativeNetRequest_setExtensionActionOptions(self, _c, *_):
        return None

    def call_declarativeNetRequest_getMatchedRules(self, _c, *_):
        return {"rulesMatchedInfo": []}
