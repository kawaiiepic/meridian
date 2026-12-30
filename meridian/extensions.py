"""WebExtensions: installing them, running them, and answering their API calls.

WebKitGTK has no extension support of its own. Content scripts run in an isolated
world per extension, background pages in a hidden web view, and extension files
are served from webkit-extension://<random id>/. See extension_api.js for the
other side of the conversation."""
import base64
import collections
import hashlib
import itertools
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from fnmatch import translate
from pathlib import Path
from urllib.parse import unquote, urlsplit

import gi
gi.require_version("JavaScriptCore", "6.0")
gi.require_version("Soup", "3.0")
from gi.repository import GdkPixbuf, Gdk, Gio, GLib, Gtk, JavaScriptCore, Soup, WebKit

from . import APP_NAME, content_rules, engine, media
from .store import CACHE, DATA

SCHEME = "webkit-extension"
API_JS = Path(__file__).with_name("extension_api.js")
ALL, TOP = WebKit.UserContentInjectedFrames.ALL_FRAMES, WebKit.UserContentInjectedFrames.TOP_FRAME
START, END = WebKit.UserScriptInjectionTime.START, WebKit.UserScriptInjectionTime.END
NO_RECEIVER = "Could not establish connection. Receiving end does not exist."
PAGE_HANDLER = "meridianExtension"
MAX_UNPACKED = 600_000_000

# What the permission dialog says about each one worth mentioning.
EXPLAIN = {
    "tabs": "See the address and title of your tabs", "history": "Read your browsing history",
    "bookmarks": "Read and add bookmarks", "downloads": "Download files",
    "clipboardRead": "Read what you copy", "notifications": "Show notifications",
    "webNavigation": "See which pages you visit", "sessions": "Reopen recently closed tabs",
    "nativeMessaging": "Exchange messages with helper programs on this computer",
}
UNSUPPORTED = {
    "webRequestBlocking": "filtering network requests as they happen",
    "proxy": "proxies", "cookies": "managing cookies",
    "identity": "browser sign-in", "privacy": "browser privacy settings", "debugger": "debugging",
    "offscreen": "offscreen pages", "sidePanel": "side panels", "userScripts": "user scripts",
    "contextualIdentities": "containers", "tabGroups": "tab groups", "tabHide": "hiding tabs",
    "browsingData": "clearing browsing data", "management": "managing other extensions",
}


class ApiError(Exception):
    pass


class Later:
    """An answer that arrives after the call returned."""
    def __init__(self):
        self.fn, self.result = None, None

    def _done(self, *result):
        if self.result is None:
            self.result = result
            if self.fn:
                self.fn(*result)

    def set(self, value=None):
        self._done(value, None)

    def fail(self, message):
        self._done(None, message)

    def then(self, fn):
        self.fn = fn
        if self.result is not None:
            fn(*self.result)


# -- match patterns -------------------------------------------------------------
def pattern_regex(p):
    if p == "<all_urls>":
        return re.compile(r"(https?|file)://")
    m = re.fullmatch(r"(\*|https?|file|wss?|ftp)://([^/]*)(/.*)?", p)
    if not m:
        return None
    scheme, host, path = m[1], m[2], m[3] or "/*"
    host = re.sub(r":[\d*]+$", "", host)
    h = ("[^/]*" if host == "*" else r"([^/]+\.)?" + re.escape(host[2:]) if host.startswith("*.")
         else re.escape(host))
    return re.compile(("https?" if scheme == "*" else scheme) + "://" + h + r"(:\d+)?"
                      + ".*".join(map(re.escape, path.split("*"))) + "$")


def matches(patterns, url):
    url = (url or "").split("#")[0]
    if url.startswith(("http", "file")) and url.count("/") == 2:
        url += "/"
    return any(r and r.match(url) for r in map(pattern_regex, patterns))


def newer(a, b):
    """Is version a later than b? 1.10 is after 1.9; 1.0 equals 1.0.0."""
    def parts(v):
        n = [int(x) for x in re.findall(r"\d+", str(v))]
        while n and n[-1] == 0:
            n.pop()
        return n
    return parts(a) > parts(b)


def for_webkit(patterns):
    out = []
    for p in patterns or ():
        out += ["http://*/*", "https://*/*", "file:///*"] if p == "<all_urls>" else [p]
    return out


# -- packages -------------------------------------------------------------------
def read_json(raw):
    """Manifests may contain // comments, which strict JSON does not."""
    text = raw.decode("utf-8-sig")
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or "", text, flags=re.S))


def unpack(source, target):
    """Unzip an .xpi into an empty directory; returns the folder with the manifest."""
    target = Path(target)
    try:
        with zipfile.ZipFile(source) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise ApiError("This extension is too large.")
            z.extractall(target)                # never writes outside the target
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
        raise ApiError("This file is not an extension, or it is damaged.") from e
    if not (target / "manifest.json").is_file():
        raise ApiError("There is no manifest.json in it, so it is not an extension.")
    return target


def gecko_of(manifest):
    """The part of a manifest that is only there for Firefox."""
    return (manifest.get("browser_specific_settings") or manifest.get("applications") or {}).get("gecko") or {}


class Extension:
    loads = 0

    def __init__(self, host, entry):
        self.host, self.app, self.entry = host, host.app, entry
        self.key = entry["key"]                       # random, also the address
        self.home = host.root / self.key
        self.files = (self.home / "files").resolve()
        self.base = f"{SCHEME}://{self.key}/"
        # Every load gets a world of its own, so a new version can start in pages
        # where the previous one has already run.
        Extension.loads += 1
        self.world = f"extension-{self.key}-{Extension.loads}"
        self.handler = f"ext{self.key}"
        self.token = uuid.uuid4().hex
        raw = read_json((self.files / "manifest.json").read_bytes())
        self.messages, self.locale = self._load_messages(raw.get("default_locale"))
        self.manifest = self._localise(raw)
        m = self.manifest
        self.v3 = m.get("manifest_version") == 3
        self.name, self.version = str(m.get("name", "Extension")), str(m.get("version", ""))
        self.id = gecko_of(m).get("id") or self.key
        self.action = m.get("action") or m.get("browser_action") or m.get("page_action")
        self.permissions, self.hosts = set(), set()
        self._grant([*m.get("permissions", []), *m.get("host_permissions", [])])
        self._grant(entry.get("granted", []))
        bg = m.get("background") or {}
        self.background = bg
        self.data = {"local": {}, "sync": {}, "session": {}, "scripts": [], "dynamic": [], "rulesets": None}
        try:
            self.data.update(json.loads((self.home / "data.json").read_text()))
        except (OSError, ValueError):
            pass
        self.data["session"] = {}
        self.session_rules, self.session_open = [], False
        self.contexts, self.ports, self.mail = {}, {}, {}
        self.programs = {}          # running helpers: port id -> (frame id, Program)
        self.waiting, self.alarms, self.menus, self.active_grants = [], {}, {}, {}
        self.state, self.tab_state = {}, collections.defaultdict(dict)
        self.view, self.bg_ready, self.reason = None, False, "startup"
        self.filter, self._save_timer = None, 0
        self._rules_busy, self._rules_again, self._rules_done = False, False, []
        self.counter = itertools.count(1)
        self._icons = {}
        self.skipped_rules = 0

    def _grant(self, items):
        for p in items:
            if isinstance(p, str):
                (self.hosts if "://" in p or p == "<all_urls>" else self.permissions).add(p)

    # -- translations
    def _load_messages(self, default):
        folder, out = self.files / "_locales", {}
        names = [n for n in GLib.get_language_names() if "." not in n and "@" not in n and n != "C"]
        have = {d.name.lower(): d for d in folder.iterdir()} if folder.is_dir() else {}
        used = default or "en"
        for n in [default, *reversed(names)]:
            if n and n.lower() in have:
                try:
                    found = read_json((have[n.lower()] / "messages.json").read_bytes())
                except (OSError, ValueError):
                    continue
                out.update({k.lower(): v for k, v in found.items() if isinstance(v, dict) and "message" in v})
                used = n
        return out, used.replace("_", "-")

    def _localise(self, value):
        if isinstance(value, str):
            return re.sub(r"__MSG_([\w@]+)__", lambda m: self.messages.get(m[1].lower(), {}).get("message", ""), value)
        if isinstance(value, dict):
            return {k: self._localise(v) for k, v in value.items()}
        return [self._localise(v) for v in value] if isinstance(value, list) else value

    # -- files
    def read(self, path):
        """A file inside the extension, or None. Links cannot lead outside."""
        f = (self.files / unquote(str(path)).split("?")[0].split("#")[0].lstrip("/")).resolve()
        if not f.is_relative_to(self.files) or not f.is_file():
            return None
        return f.read_bytes()

    def text(self, path):
        raw = self.read(path)
        if raw is None:
            raise ApiError(f"Could not load file: “{path}”.")
        return raw.decode("utf-8-sig", "replace")

    def web_accessible(self, path):
        for w in self.manifest.get("web_accessible_resources") or []:
            for p in ([w] if isinstance(w, str) else w.get("resources", [])):
                if re.match(translate(p.lstrip("/")), path.lstrip("/")):
                    return True
        return False

    # -- scripts
    def api_source(self, kind, popup=False):
        cfg = {"id": self.id, "host": self.key, "base": self.base, "kind": kind, "manifest": self.manifest,
               "messages": self.messages, "locale": self.locale, "popup": popup,
               "handler": PAGE_HANDLER if kind == "page" else self.handler,
               "token": self.token if kind == "page" else None,
               "permissions": sorted(self.permissions)}
        return self.host.api_js.replace("__CFG__", json.dumps(cfg))

    def scripts(self):
        """(source, frames, time, isolated, allow, block) for every content script."""
        out = []
        for cs in [*(self.manifest.get("content_scripts") or []), *self.data["scripts"]]:
            allow = for_webkit(cs.get("matches"))
            if not allow:
                continue
            block = for_webkit(cs.get("exclude_matches") or cs.get("excludeMatches"))
            frames = ALL if cs.get("all_frames") or cs.get("allFrames") else TOP
            when = START if (cs.get("run_at") or cs.get("runAt")) == "document_start" else END
            globs = cs.get("include_globs"), cs.get("exclude_globs")
            for f in cs.get("js") or []:
                try:
                    source = self.text(f)
                except ApiError:
                    continue
                if any(globs):
                    test = [f"{'!' if no else ''}{json.dumps([translate(g) for g in gs])}.some(g => "
                            "new RegExp(g.replace('(?s:', '(?:').replace(/\\\\[zZ]$/, '$'), 's').test(location.href))"
                            for no, gs in enumerate(globs) if gs]
                    source = f"if ({' && '.join(test)}) {{\n{source}\n}}"
                out.append((source + f"\n//# sourceURL={self.base}{f.lstrip('/')}", frames, when,
                            cs.get("world") != "MAIN", allow, block))
        return out

    def styles(self):
        for cs in [*(self.manifest.get("content_scripts") or []), *self.data["scripts"]]:
            allow = for_webkit(cs.get("matches"))
            for f in cs.get("css") or [] if allow else []:
                try:
                    source = self.text(f).replace("__MSG_@@extension_id__", self.key)
                except ApiError:
                    continue
                yield (re.sub(r"(chrome|moz)-extension://", SCHEME + "://", source),
                       ALL if cs.get("all_frames") or cs.get("allFrames") else TOP, allow,
                       for_webkit(cs.get("exclude_matches") or cs.get("excludeMatches")))

    # -- background
    def background_page(self):
        bg = self.background
        kind = ' type="module"' if bg.get("type") == "module" else ""
        files = bg.get("scripts", [])
        tags = "".join(f'<script{kind} src="/{GLib.markup_escape_text(f.lstrip("/"))}"></script>' for f in files)
        return f"<!doctype html><meta charset=utf-8><title>{GLib.markup_escape_text(self.name)}</title>{tags}"

    def start(self, reason="startup"):
        self.reason = reason
        self.build_rules()
        self._bind_keys(True)
        if not self.background:
            return
        self.view = self.host.make_view(self)
        self.view.connect("web-process-terminated", lambda *_: GLib.timeout_add(1500, self._restart))
        page = self.background.get("page")
        self.view.load_uri(self.base + (page.lstrip("/") if page else "_background.html"))

    def _restart(self):
        if self.view:
            self.bg_ready = False
            self.view.reload()
        return False

    def stop(self):
        self._bind_keys(False)
        for c in list(self.contexts.values()):
            c.close()
        self.contexts.clear()
        for _, program in self.programs.values():
            program.kill()
        self.programs.clear()
        for a in self.alarms.values():
            GLib.source_remove(a["source"])
        self.alarms.clear()
        self.waiting.clear()
        if self.view:
            view, self.view = self.view, None
            view.terminate_web_process()
        self.bg_ready = False
        self.save_now()

    def _bind_keys(self, on):
        from .app import SHORTCUTS
        taken = {k.lower() for ks in SHORTCUTS.values() for k in ks}
        for name, c in (self.manifest.get("commands") or {}).items():
            keys = (c.get("suggested_key") or {})
            key = keys.get("linux") or keys.get("default") if isinstance(keys, dict) else keys
            c["shortcut"] = ""
            if not key:
                continue
            *mods, k = [x.strip() for x in key.split("+")]
            special = {"Comma": "comma", "Period": "period", "Space": "space", "PageUp": "Page_Up", "PageDown": "Page_Down"}
            mods = ["Ctrl" if x in ("Command", "MacCtrl") else x for x in mods]
            # The browser's own shortcut wins; the extension then gets Alt in place of Shift.
            for mods in (mods, ["Alt" if x == "Shift" else x for x in mods]):
                accel = "".join(f"<{x}>" for x in mods) + special.get(k, k.lower() if len(k) == 1 else k)
                order = "".join(sorted(re.findall("<.*?>", accel.lower()))) + accel.split(">")[-1].lower()
                if order not in {"".join(sorted(re.findall("<.*?>", t))) + t.split(">")[-1] for t in taken}:
                    break
            else:
                continue
            c["shortcut"] = "+".join([*mods, k])
            self.app.set_accels_for_action(f"app.extension-command(('{self.key}', '{GLib.strescape(name, None)}'))",
                                           [accel] if on else [])

    # -- saving
    def save(self):
        if not self._save_timer:
            self._save_timer = GLib.timeout_add(500, self.save_now)

    def save_now(self):
        if self._save_timer:
            GLib.source_remove(self._save_timer)
            self._save_timer = 0
        if self.home.is_dir():
            keep = {k: v for k, v in self.data.items() if k != "session"}
            keep["scripts"] = [s for s in keep["scripts"] if s.get("persistAcrossSessions", True)]
            tmp = self.home / "data.json.new"
            try:
                tmp.write_text(json.dumps(keep))
                os.chmod(tmp, 0o600)
                tmp.replace(self.home / "data.json")
            except OSError as e:         # a full disk; the previous file is intact
                print(f"{self.name}: its data could not be saved: {e.strerror}")
        return False

    # -- events
    def emit(self, name, *args, content=False):
        got = False
        for c in list(self.contexts.values()):
            if c.page or content:
                c.push(name, list(args))
                got = got or c.background
        if self.background and not self.bg_ready and not got:
            self.waiting.append(lambda c: c.push(name, list(args)))

    def ready(self, ctx):
        """The background page said hello."""
        self.bg_ready = True
        if self.reason in ("install", "update"):
            ctx.push("runtime.onInstalled", [{"reason": self.reason, "temporary": False}])
        elif self.reason == "startup":
            ctx.push("runtime.onStartup", [])
        self.reason = None
        waiting, self.waiting = self.waiting, []
        for fn in waiting:
            fn(ctx)

    def can_reach(self, tab):
        url = tab.address
        return matches(self.hosts, url) or self.active_grants.get(tab.id) == url

    # -- toolbar state
    def prop(self, name, tab=None, default=None):
        if tab and name in self.tab_state.get(tab.id, {}):
            return self.tab_state[tab.id][name]
        return self.state.get(name, default)

    def popup(self, tab=None):
        return self.prop("popup", tab, (self.action or {}).get("default_popup") or "")

    def title(self, tab=None):
        return self.prop("title", tab, (self.action or {}).get("default_title")) or self.name

    def icon(self, tab=None, size=40):
        """A texture for the toolbar, or for settings when there is no tab."""
        want = self.prop("icon", tab) if tab else None
        for spec in (want, (self.action or {}).get("default_icon") if tab else None, self.manifest.get("icons"),
                     (self.action or {}).get("default_icon")):
            if isinstance(spec, dict) and spec:
                by_size = sorted(((int(k), v) for k, v in spec.items() if str(k).isdigit()), key=lambda x: x[0])
                spec = next((v for k, v in by_size if k >= size), by_size[-1][1] if by_size else None)
            if not isinstance(spec, str) or not spec:
                continue
            key = (hashlib.sha1(spec.encode()).digest(), size)
            if key not in self._icons:
                if len(self._icons) > 40:
                    self._icons.clear()
                self._icons[key] = self._decode(spec, size)
            if self._icons[key]:
                return self._icons[key]
        return None

    def _decode(self, spec, size):
        try:
            raw = base64.b64decode(spec.split(",", 1)[1]) if spec.startswith("data:") else self.read(spec.replace(self.base, ""))
            if not raw:
                return None
            pix = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
                Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(raw)), size, size, True, None)
            return Gdk.Texture.new_for_pixbuf(pix)
        except (GLib.Error, ValueError, IndexError):
            return None

    # -- network rules
    def rulesets(self):
        listed = (self.manifest.get("declarative_net_request") or {}).get("rule_resources") or []
        on = self.data["rulesets"]
        return listed, [r["id"] for r in listed if (r.get("enabled", True) if on is None else r["id"] in on)]

    def build_rules(self, done=None):
        """Compile this extension's blocking rules away from the main thread, one
        list at a time. Changes made meanwhile are picked up by one more round."""
        if done:
            self._rules_done.append(done)
        if self._rules_busy:
            self._rules_again = True
            return
        self._rules_busy = True
        self._compile_rules()

    def _rules_finished(self, error=None):
        if self._rules_again:
            self._rules_again = False
            self._compile_rules()
            return
        self._rules_busy = False
        waiting, self._rules_done = self._rules_done, []
        for fn in waiting:
            fn(error)

    def _compile_rules(self):
        listed, on = self.rulesets()
        paths = [r["path"] for r in listed if r["id"] in on]
        extra = json.loads(json.dumps([*self.data["dynamic"], *self.session_rules]))
        if not paths and not extra:
            self._use_filter(None)
            self._rules_finished()
            return

        def work():
            rules = list(extra)
            for p in paths:
                try:
                    rules += read_json(self.read(p) or b"[]")
                except ValueError:
                    pass
            made, skipped = content_rules.convert(rules)
            raw = json.dumps(made).encode()
            GLib.idle_add(compile_, raw, skipped, bool(made))

        def compile_(raw, skipped, any_):
            self.skipped_rules = skipped
            if not any_:
                self._use_filter(None)
                self._rules_finished()
                return
            name = f"ext-{self.key}-{hashlib.sha256(raw).hexdigest()[:20]}"

            def saved(store, res):
                error = None
                try:
                    found = store.save_finish(res)
                    self._use_filter(found)
                except GLib.Error as e:
                    error = e.message
                    print(f"{self.name}: blocking rules were rejected: {e.message}")
                self._rules_finished(error)

            def loaded(store, res):
                try:
                    found = store.load_finish(res)
                except GLib.Error:
                    store.save(name, GLib.Bytes.new(raw), None, saved)
                    return
                self._use_filter(found)
                self._rules_finished()
            self.host.filters.load(name, None, loaded)
        threading.Thread(target=work, daemon=True).start()

    def _use_filter(self, new):
        if new and not (self.entry["enabled"] and self in self.host.all):
            new = None
        old, self.filter = self.filter, new
        for m in self.host.managers():
            if old:
                m.remove_filter(old)
            if new:
                m.add_filter(new)
        if old and new and old.get_identifier() != new.get_identifier():
            self.host.filters.remove(old.get_identifier(), None, lambda *_: None)


class Context:
    """One frame that has the API: a content script world or an extension page."""
    def __init__(self, ext, cid, tab, view, page):
        self.ext, self.id, self.tab, self.view, self.page = ext, cid, tab, view, page
        self.url, self.top, self.frame = "", True, 0
        self.queue, self.held = [], None
        self.background = page and view is ext.view

    def push(self, name, args):
        self.queue.append({"n": name, "a": args})
        if self.held:
            held, self.held = self.held, None
            held.set(self.take())

    def take(self):
        q, self.queue = self.queue, []
        return q

    def close(self):
        self.ext.contexts.pop(self.id, None)
        if self.held:
            held, self.held = self.held, None
            held.fail("gone")
        for mid, mail in list(self.ext.mail.items()):
            if self.id in mail["left"]:
                self.ext.host.answer(self.ext, mid, self.id, "none", False)
        for pid in [p for p, x in self.ext.ports.items() if x["a"] == self.id or self.id in x["b"]]:
            self.ext.host.close_port(self.ext, pid, self.id)
        for pid in [p for p, (owner, _) in self.ext.programs.items() if owner == self.id]:
            self.ext.programs.pop(pid)[1].close()

    def sender(self):
        info = {"id": self.ext.id, "url": self.url, "origin": "://".join(urlsplit(self.url)[:2])}
        if self.tab:
            info.update(tab=self.ext.host.tab_info(self.ext, self.tab), frameId=self.frame)
        return info


from .extension_calls import Calls      # noqa: E402  (needs the names above)


class ExtensionHost(Calls):
    def __init__(self, app):
        self.app, self.store = app, app.store
        self.root = DATA / "extensions"
        self.root.mkdir(parents=True, exist_ok=True)
        self.api_js = API_JS.read_text()
        self.filters = WebKit.UserContentFilterStore.new(str(CACHE / "filters"))
        self.index = self.root / "index.json"
        self.all, self.errors, self.checking = [], [], False
        self._switching = 0
        self._mid, self._frames = itertools.count(1), itertools.count(1)
        self._shown = set()                 # (view, extension) that opened one of its pages
        self.popover = None

        context = WebKit.WebContext.get_default()
        guard = context.get_security_manager()
        guard.register_uri_scheme_as_secure(SCHEME)
        guard.register_uri_scheme_as_cors_enabled(SCHEME)
        context.register_uri_scheme(SCHEME, self._serve)
        features = WebKit.Settings.get_all_features()
        # Extensions look at the browser's name to choose how to work; one that sees
        # Safari would expect a Mac app to talk to.
        self.settings = WebKit.Settings(
            enable_developer_extras=True, javascript_can_access_clipboard=True,
            user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:147.0) Gecko/20100101 Firefox/147.0")
        for i in range(features.get_length()):
            # Background pages are never visible, but their timers matter.
            if features.get(i).get_identifier() in ("HiddenPageDOMTimerThrottling", "HiddenPageCSSAnimationSuspension",
                                                    "PreferPageRenderingUpdatesNear60FPS"):
                self.settings.set_feature_enabled(features.get(i), False)

        a = Gio.SimpleAction.new("extension-command", GLib.VariantType.new("(ss)"))
        a.connect("activate", lambda _a, v: self.command(*v.unpack()))
        app.add_action(a)
        a = Gio.SimpleAction.new("extension-notification", GLib.VariantType.new("(ss)"))
        a.connect("activate", lambda _a, v: self._notified(*v.unpack()))
        app.add_action(a)

        try:
            entries = json.loads(self.index.read_text())
        except (OSError, ValueError):
            entries = []
        for e in entries:
            try:
                self.all.append(self._apply_update(e) or Extension(self, e))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
                print(f"Extension {e.get('name')} could not be loaded: {err}")
                self.errors.append(e)

    def start(self):
        for x in self.enabled():
            x.start("update" if x.entry.pop("updated", None) else "startup")
        self._save_index()
        # Not while everything is still loading, then whenever a day has passed.
        GLib.timeout_add_seconds(40, lambda: self._daily() and False)
        GLib.timeout_add_seconds(1800, self._daily)

    def _daily(self):
        if self.store.pref("update_extensions") and abs(time.time() - self.store.data["extensions_checked"]) > 86400:
            self.check_updates()
        return True

    def enabled(self):
        return [x for x in self.all if x.entry["enabled"]]

    def by_key(self, key):
        return next((x for x in self.all if x.key == key), None)

    def _save_index(self):
        tmp = self.index.with_suffix(".new")
        tmp.write_text(json.dumps([x.entry for x in self.all] + self.errors, indent=1))
        tmp.replace(self.index)

    # -- web views -------------------------------------------------------------
    def tabs(self):
        return [t for w in self.app.windows if not w.is_private for t in w.tabs]

    def managers(self):
        return [t.ucm for t in self.tabs()]

    def equip(self, manager, tab=None, only=None, popup=False):
        """Add the scripts, styles and filters of every enabled extension. Views
        belonging to an extension get only that one, and only its pages."""
        connected = manager.__dict__.setdefault("connected", set())
        for x in [only] if only else self.enabled():
            manager.add_script(WebKit.UserScript.new(x.api_source("page", popup), ALL, START, [x.base + "*"], None))
            if only:
                continue
            if x.world not in connected:
                manager.register_script_message_handler_with_reply(x.handler, x.world)
            if x.handler not in connected:
                manager.connect(f"script-message-with-reply-received::{x.handler}",
                                lambda _m, v, r, k=x.key: self._receive(v, r, tab, tab.view, k))
            connected.update((x.world, x.handler))
            manager.add_script(WebKit.UserScript.new_for_world(
                x.api_source("content"), ALL, START, x.world, for_webkit(["<all_urls>"]), None))
            for source, frames, when, isolated, allow, block in x.scripts():
                manager.add_script(
                    WebKit.UserScript.new_for_world(source, frames, when, x.world, allow, block) if isolated
                    else WebKit.UserScript.new(source, frames, when, allow, block))
            for source, frames, allow, block in x.styles():
                # WebKitGTK ignores author-level sheets, and in a user-level one only
                # !important rules win. So the page also gets it as its last sheet.
                manager.add_style_sheet(WebKit.UserStyleSheet.new(
                    source, frames, WebKit.UserStyleLevel.USER, allow, block))
                manager.add_script(WebKit.UserScript.new_for_world(
                    f"globalThis.__meridianCSS && __meridianCSS({json.dumps(source)}, true)",
                    frames, START, x.world, allow, block))
            if x.filter:
                manager.add_filter(x.filter)

    def refresh(self):
        """After a change. Pages already open keep what they have until reloaded."""
        for t in self.tabs():
            t.ucm.remove_all_scripts()
            t.ucm.remove_all_style_sheets()
            media.add_scripts(t.ucm)
            self.equip(t.ucm, t)
        self.changed()

    def join_open_pages(self, x):
        """Start an extension that was just added or replaced in pages that are
        already open. Frames inside them get it on their next load."""
        for t in self.tabs():
            url = t.address
            if t.pending or t.error_for or not url.startswith(("http://", "https://", "file://")):
                continue
            sheets = [s for s, _f, allow, block in x.styles() if matches(allow, url) and not matches(block, url)]
            scripts = [s for s, _f, _when, isolated, allow, block in x.scripts()
                       if isolated and matches(allow, url) and not matches(block, url)]
            if not sheets and not scripts:
                continue
            for source in [x.api_source("content"),
                           *(f"globalThis.__meridianCSS && __meridianCSS({json.dumps(s)}, true)" for s in sheets), *scripts]:
                t.view.evaluate_javascript(source + "\n;0", -1, x.world, None, None, None)

    def changed(self):
        for w in self.app.windows:
            w.fill_extensions()
        self.app.extension_ui.changed()

    def allow_page(self, view, tab):
        """Let extension pages in this view reach us. Done only once one is opened,
        so ordinary sites never see a message handler."""
        m = view.get_user_content_manager()
        if not m.__dict__.get("page_handler"):
            m.page_handler = True
            m.register_script_message_handler_with_reply(PAGE_HANDLER, None)
            m.connect(f"script-message-with-reply-received::{PAGE_HANDLER}",
                      lambda _m, v, r: self._receive(v, r, tab, view, None))

    def make_view(self, x, popup=False):
        """A view for a background page or popup, which can only show that extension."""
        m = WebKit.UserContentManager()
        self.equip(m, only=x, popup=popup)
        view = WebKit.WebView(user_content_manager=m, settings=self.settings, network_session=self.app.session)
        self.allow_page(view, None)
        # These may fetch from the sites the extension was allowed on.
        view.set_cors_allowlist([p for h in for_webkit(sorted(x.hosts)) for p in [h] if not h.startswith("file")] or None)

        def policy(_v, decision, kind):
            if kind == WebKit.PolicyDecisionType.RESPONSE:
                return False
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri.startswith((x.base, "about:", "blob:", "data:")) and kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
                return False
            decision.ignore()
            if popup and decision.get_navigation_action().is_user_gesture() and uri.startswith(("http", x.base)):
                self.open_tab(uri)
            return True

        def create(_v, action):
            uri = action.get_request().get_uri()
            if uri.startswith(("http", x.base)):
                self.open_tab(uri)
        view.connect("decide-policy", policy)
        view.connect("create", create)
        return view

    def _serve(self, request):
        view = request.get_web_view()
        u = urlsplit(request.get_uri())
        x, path = self.by_key(u.netloc), unquote(u.path)

        def fail():
            request.finish_error(GLib.Error.new_literal(Gio.io_error_quark(), "Not found", Gio.IOErrorEnum.NOT_FOUND))
        if not x or not x.entry["enabled"] or not view:
            return fail()
        own = (view.get_uri() or "").startswith(x.base)
        # Other sites may only load what the extension shares with them.
        if not own and (hash(view), x.key) not in self._shown and not x.web_accessible(path):
            return fail()
        raw = x.background_page().encode() if path == "/_background.html" and view is x.view else x.read(path)
        if raw is None:
            return fail()
        kind = {".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json", ".wasm": "application/wasm",
                ".html": "text/html", ".htm": "text/html", ".svg": "image/svg+xml", ".css": "text/css", ".woff2": "font/woff2",
                }.get(os.path.splitext(path)[1].lower()) or mimetypes.guess_type(path)[0] or "application/octet-stream"
        if kind == "text/html":
            if not own:
                self._shown.add((hash(view), x.key))
            self.allow_page(view, next((t for t in self.tabs() if t.view is view), None))
        elif kind == "text/css":
            raw = raw.replace(b"__MSG_@@extension_id__", x.key.encode()).replace(b"chrome-extension://", SCHEME.encode() + b"://")
        response = WebKit.URISchemeResponse.new(Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(raw)), len(raw))
        response.set_content_type(kind + ("; charset=utf-8" if kind.startswith("text/") else ""))
        headers = Soup.MessageHeaders.new(Soup.MessageHeadersType.RESPONSE)
        headers.append("Access-Control-Allow-Origin", "*")
        headers.append("Content-Type", kind + ("; charset=utf-8" if kind.startswith("text/") else ""))
        if kind == "text/html":
            csp = x.manifest.get("content_security_policy")
            csp = csp.get("extension_pages") if isinstance(csp, dict) else csp
            csp = csp or "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'"
            headers.append("Content-Security-Policy", csp)
        response.set_http_headers(headers)
        request.finish_with_response(response)

    def may_open(self, uri, tab):
        """Can a page in this tab navigate to an extension's page?"""
        u = urlsplit(uri)
        x = self.by_key(u.netloc)
        return bool(x and x.entry["enabled"] and not tab.win.is_private
                    and (tab.address.startswith(x.base) or tab.opening == uri or x.web_accessible(u.path)))

    # -- conversation ------------------------------------------------------------
    def _receive(self, value, reply, tab, view, key):
        js = engine.keep(value)

        def answer(result, error):
            out = {"e": error} if error is not None else {"v": result} if result is not None else {}
            reply.return_value(JavaScriptCore.Value.new_string(js, json.dumps(out)))
        try:
            m = json.loads(value.to_string())
            method, args, cid = m["m"], m["a"], m["c"]
            page = key is None
            x = next((x for x in self.enabled() if x.token == m.get("t")), None) if page else self.by_key(key)
            if not x or not x.entry["enabled"] or tab and tab.closed:
                raise ApiError("gone")
            ctx = x.contexts.get(cid)
            if method == "hello":
                ctx = x.contexts[cid] = ctx or Context(x, cid, tab, view, page)
                ctx.url, ctx.top = str(args[0]), bool(args[1])
                ctx.frame = 0 if ctx.top else ctx.frame or next(self._frames)
                if ctx.top:         # a new page: whatever was in this view before is gone
                    for c in [c for c in x.contexts.values() if c.view is view and c is not ctx]:
                        c.close()
                if ctx.background:
                    x.ready(ctx)
                elif self.popover and view is self.popover.view:
                    self.popup_shown(x, True)
                result = None
            elif not ctx:
                raise ApiError("gone")
            elif method == "poll":
                if ctx.held:
                    ctx.held.set([])
                result = Later()
                if ctx.queue:
                    result.set(ctx.take())
                else:
                    ctx.held = result
            else:
                name = "call_" + method.replace(".", "_")
                fn = getattr(self, name, None)
                if not fn or not page and not (method.startswith(("storage.", "port.")) or method in
                                               ("send", "reply", "bye", "runtime.openOptionsPage")):
                    raise ApiError(f"{method} is not available in {APP_NAME}.")
                while args and args[-1] is None and method != "reply":
                    args.pop()
                result = fn(ctx, *args)
        except ApiError as e:
            answer(None, str(e))
            return True
        except Exception as e:      # one bad call must not take the browser down
            answer(None, f"{type(e).__name__}: {e}")
            return True
        if isinstance(result, Later):
            result.then(answer)
        else:
            answer(result, None)
        return True

    def answer(self, x, mid, cid, how, value):
        mail = x.mail.get(mid)
        if not mail or cid not in mail["left"]:
            return
        mail["left"].discard(cid)
        mail["heard"] = mail["heard"] or how != "none" or bool(value)
        if how == "value":
            mail["later"].set(value)
        elif how == "error":
            mail["later"].fail(str(value))
        elif not mail["left"]:
            mail["later"].set(None) if mail["heard"] else mail["later"].fail(NO_RECEIVER)
        if how != "none" or not mail["left"]:
            del x.mail[mid]

    def popup_shown(self, x, on):
        """Keeps extension.getViews({type: "popup"}) right in the background page."""
        for c in list(x.contexts.values()):
            if c.page and not (self.popover and c.view is self.popover.view):
                c.push("popup", {"on": on})

    def close_port(self, x, pid, cid, error=None):
        port = x.ports.get(pid)
        if not port:
            return
        if port["a"] == cid:
            others = port["b"]
            del x.ports[pid]
        else:
            port["b"].discard(cid)
            if port["b"]:
                return
            others = [port["a"]]
            del x.ports[pid]
            error = error or (None if port["used"] else NO_RECEIVER)
        for o in others:
            if o in x.contexts:
                x.contexts[o].push("port.closed", {"pid": pid, "error": error})

    # -- things that happen in the browser ------------------------------------------
    def tab_event(self, name, tab, *args):
        if tab.win.is_private:
            return
        for x in self.enabled():
            if name == "tabs.onUpdated":
                info = {k: v for k, v in args[0].items() if k == "status" or self.sees(x, tab)}
                if info:
                    x.emit(name, tab.id, info, self.tab_info(x, tab))
            elif name == "tabs.onCreated":
                x.emit(name, self.tab_info(x, tab))
            elif name.startswith("webNavigation."):
                if "webNavigation" in x.permissions:
                    x.emit(name, {"tabId": tab.id, "url": tab.address, "frameId": 0, "parentFrameId": -1, "processId": -1,
                                  "timeStamp": time.time() * 1000, "transitionType": "link", "transitionQualifiers": []})
            else:
                x.emit(name, *args)

    def tab_moved_on(self, tab):
        """A new page was committed in this tab."""
        self._shown = {s for s in self._shown if s[0] != hash(tab.view)}
        for x in self.enabled():
            if x.active_grants.get(tab.id) != tab.address:
                x.active_grants.pop(tab.id, None)
            if x.tab_state.pop(tab.id, None):
                self.changed()

    def tab_gone(self, tab):
        self.tab_event("tabs.onRemoved", tab, tab.id, {"windowId": tab.win.get_id(), "isWindowClosing": False})
        for x in self.all:
            for c in [c for c in x.contexts.values() if c.tab is tab]:
                c.close()
            x.tab_state.pop(tab.id, None)
            x.active_grants.pop(tab.id, None)

    def click(self, x, win, button=None):
        """Its toolbar button, menu entry or shortcut was used."""
        tab = win.active
        x.active_grants[tab.id] = tab.address
        popup = x.popup(tab)
        if popup:
            win.show_extension_popup(x, x.base + popup.replace(x.base, "").lstrip("/"), button)
        else:
            x.emit("action.onClicked", self.tab_info(x, tab), {"modifiers": [], "button": 0})

    def command(self, key, name):
        x, win = self.by_key(key), self.app.get_active_window()
        if not x or not x.entry["enabled"] or win not in self.app.windows or win.is_private:
            return
        if name in ("_execute_action", "_execute_browser_action", "_execute_page_action"):
            self.click(x, win)
        else:
            x.active_grants[win.active.id] = win.active.address
            x.emit("commands.onCommand", name, self.tab_info(x, win.active))

    def _notified(self, key, nid):
        x = self.by_key(key)
        if x:
            x.emit("notifications.onClicked", nid)

    def context_items(self, tab, hit, menu):
        """Entries extensions want in the page's right-click menu."""
        where = {"all", "page"}
        if hit.context_is_link():
            where = {"all", "link"}
        if hit.context_is_image():
            where = where - {"page"} | {"image"}
        if hit.context_is_media():
            where = where - {"page"} | {"video", "audio"}
        if hit.context_is_editable():
            where = where - {"page"} | {"editable"}
        if hit.context_is_selection():
            where = where - {"page"} | {"selection"}
        keep = tab._menu_actions

        def build(x, parent):
            items = []
            for d in x.menus.values():
                if d.get("parentId") != parent or d.get("visible") is False or not where & set(d.get("contexts") or ["page"]):
                    continue
                url = next((u for u in (hit.get_link_uri() if d.get("targetUrlPatterns") else None, tab.address) if u), "")
                if d.get("documentUrlPatterns") and not matches(d["documentUrlPatterns"], tab.address):
                    continue
                if d.get("targetUrlPatterns") and not matches(d["targetUrlPatterns"], url):
                    continue
                if d.get("type") == "separator":
                    items.append(WebKit.ContextMenuItem.new_separator())
                    continue
                title = re.sub(r"&(.)", r"\1", str(d.get("title", ""))).replace("%s", "selection")
                inner = build(x, d["id"])
                if inner:
                    items.append(WebKit.ContextMenuItem.new_with_submenu(title, WebKit.ContextMenu.new_with_items(inner)))
                    continue
                mark = {"checkbox": "✓ ", "radio": "• "}.get(d.get("type"), "") if d.get("checked") else ""
                act = Gio.SimpleAction.new(f"ext{len(keep)}", None)
                act.set_enabled(d.get("enabled") is not False)
                act.connect("activate", lambda *_, d=d: self._menu_clicked(x, tab, hit, d))
                keep.append(act)
                items.append(WebKit.ContextMenuItem.new_from_gaction(act, mark + title, None))
            return items
        for x in self.enabled():
            items = build(x, None)
            if items:
                menu.append(WebKit.ContextMenuItem.new_separator())
                if len(items) > 1:
                    items = [WebKit.ContextMenuItem.new_with_submenu(x.name, WebKit.ContextMenu.new_with_items(items))]
                menu.append(items[0])

    def _menu_clicked(self, x, tab, hit, d):
        info = {"menuItemId": d["id"], "pageUrl": tab.address, "editable": hit.context_is_editable(), "frameId": 0, "modifiers": []}
        if d.get("parentId"):
            info["parentMenuItemId"] = d["parentId"]
        if hit.context_is_link():
            info.update(linkUrl=hit.get_link_uri(), linkText=hit.get_link_label() or "")
        if hit.context_is_image():
            info.update(srcUrl=hit.get_image_uri(), mediaType="image")
        elif hit.context_is_media():
            info.update(srcUrl=hit.get_media_uri(), mediaType="video")
        if d.get("type") in ("checkbox", "radio"):
            info["wasChecked"] = bool(d.get("checked"))
            if d["type"] == "radio":
                for o in x.menus.values():
                    if o.get("type") == "radio" and o.get("parentId") == d.get("parentId"):
                        o["checked"] = False
            info["checked"] = d["checked"] = d["type"] == "radio" or not d.get("checked")
        x.active_grants[tab.id] = tab.address

        def go(text):
            if text:
                info["selectionText"] = text
            x.emit("contextMenus.onClicked", info, self.tab_info(x, tab))
        tab.run_js("String(getSelection())", go)

    # -- installing ------------------------------------------------------------------
    def prepare(self, source, origin=None):
        """Unpack and check a package without turning anything on. Safe to run in a
        thread. Returns a description to show before install()."""
        work = Path(tempfile.mkdtemp(prefix=".new-", dir=self.root))
        try:
            files = unpack(source, work / "in")
            m = read_json((files / "manifest.json").read_bytes())
            if not isinstance(m, dict) or m.get("manifest_version") not in (2, 3) or not m.get("name"):
                raise ApiError("Its manifest.json is not one Meridian can use.")
            if m.get("theme") and not (m.get("background") or m.get("content_scripts")):
                raise ApiError("This is a theme. Meridian only supports extensions.")
            if not origin:
                origin = gecko_of(m).get("id")      # the add-on site knows it by this as well
                if not origin:
                    raise ApiError("This extension was not made for Firefox. Look for it on addons.mozilla.org instead.")
            key = uuid.uuid4().hex
            home = work / key
            home.mkdir()
            files.rename(home / "files")
            return work, key, m, origin
        except (OSError, ValueError, UnicodeError) as e:
            shutil.rmtree(work, ignore_errors=True)
            raise ApiError(f"It could not be read. {e}") from e
        except ApiError:
            shutil.rmtree(work, ignore_errors=True)
            raise

    def describe(self, prepared):
        """(name, version, what it can do, what will not work)"""
        work, key, m, _origin = prepared
        trial = self._trial(work, key)
        wide = any(h in ("<all_urls>", "*://*/*", "http://*/*", "https://*/*") for h in
                   [*trial.hosts, *(p for c in m.get("content_scripts") or [] for p in c.get("matches") or [])])
        can = []
        if wide:
            can.append("Read and change everything on every website you visit, including what you type")
        else:
            sites = sorted({urlsplit(p.replace("*://", "https://")).netloc.removeprefix("*.") for p in
                            [*trial.hosts, *(p for c in m.get("content_scripts") or [] for p in c.get("matches") or [])]})
            if sites:
                more = f" and {len(sites) - 4} more" if len(sites) > 4 else ""
                can.append("Read and change pages on " + ", ".join(sites[:4]) + more)
        can += [text for p, text in EXPLAIN.items() if p in trial.permissions]
        if trial.permissions & {"declarativeNetRequest", "declarativeNetRequestWithHostAccess"}:
            can.append("Block content on pages")
        return trial.name, trial.version, can, [t for p, t in UNSUPPORTED.items() if p in trial.permissions]

    def _trial(self, work, key):
        root, self.root = self.root, work
        try:
            return Extension(self, {"key": key, "enabled": False})
        finally:
            self.root = root

    def existing(self, prepared):
        """An installed copy that this package would update."""
        trial = self._trial(prepared[0], prepared[1])
        return next((x for x in self.all if (x.id == trial.id if trial.id != trial.key else x.name == trial.name)), None)

    def discard(self, prepared):
        shutil.rmtree(prepared[0], ignore_errors=True)

    def install(self, prepared):
        work, key, _m, origin = prepared
        old = self.existing(prepared)
        if old:             # same address and stored data, new files
            old.stop()
            old._use_filter(None)
            shutil.rmtree(old.files, ignore_errors=True)
            shutil.rmtree(old.home / "next", ignore_errors=True)
            old.entry.pop("needs_ok", None)
            (work / key / "files").rename(old.home / "files")
            entry = {**old.entry, "enabled": True, "origin": origin or old.entry.get("origin")}
            at = self.all.index(old)
        else:
            (work / key).rename(self.root / key)
            entry, at = {"key": key, "enabled": True, "origin": origin}, len(self.all)
        shutil.rmtree(work, ignore_errors=True)
        x = Extension(self, entry)
        entry["name"] = x.name
        self.all[at:at + 1] = [x]
        self._save_index()
        self.refresh()
        x.start("update" if old else "install")
        self.join_open_pages(x)
        return x

    def set_enabled(self, x, on):
        if x.entry["enabled"] == on:
            return
        if on:
            i = self.all.index(x)
            x.entry["enabled"] = True
            x = self.all[i] = Extension(self, x.entry)
            self.refresh()
            x.start(None)
            self.join_open_pages(x)
        else:
            x.stop()
            x._use_filter(None)
            x.entry["enabled"] = False
            self.refresh()
        self._save_index()

    def remove(self, x):
        self.set_enabled(x, False)
        self.all.remove(x)
        self._save_index()
        shutil.rmtree(x.home, ignore_errors=True)
        self.changed()

    # -- updates -------------------------------------------------------------------------
    # A new version is unpacked into <home>/next and takes over at once, unless one of the
    # extension's own pages is open: then when that is closed, or at the next launch.
    # One that wants more access waits for the user.
    def updatable(self, x):
        return bool(x.entry.get("origin"))

    def waiting(self, x):
        """The version that is ready to take over, if any."""
        try:
            return str(read_json((x.home / "next" / "manifest.json").read_bytes()).get("version", ""))
        except (OSError, ValueError, AttributeError):
            return None

    def _access(self, x):
        """What it can do, as a set that can be compared between versions."""
        sites = {*x.hosts, *(p for c in x.manifest.get("content_scripts") or [] for p in c.get("matches") or [])}
        if sites & {"<all_urls>", "*://*/*"} or {"http://*/*", "https://*/*"} <= sites:
            sites = {"every site"}
        return sites, x.permissions & {*EXPLAIN, "declarativeNetRequest", "declarativeNetRequestWithHostAccess", *UNSUPPORTED}

    def wants_more(self, x, prepared):
        (sites, may), (new_sites, new_may) = self._access(x), self._access(self._trial(prepared[0], prepared[1]))
        return bool(new_may - may) or "every site" not in sites and bool(new_sites - sites)

    def check_updates(self, done=None):
        """Look for new versions, one extension after another; done(how many, error)."""
        if self.checking:
            return
        self.checking, found, problem = True, [0], [None]
        queue = [x for x in self.all if self.updatable(x)]

        def step():
            if not queue:
                self.checking = False
                if not problem[0]:      # after a failure, try again in half an hour
                    self.store.data["extensions_checked"] = time.time()
                    self.store.save_soon()
                self._switch_soon()
                self.changed()
                if done:
                    done(found[0], problem[0])
                return
            x = queue.pop(0)
            have = self.waiting(x) or x.version
            self.fetch(x.entry["origin"], lambda prepared, error: got(x, prepared, error), newer_than=have)

        def got(x, prepared, error):
            if error:
                problem[0] = error
            elif prepared:
                try:
                    if x not in self.all or self.existing(prepared) is not x:
                        self.discard(prepared)      # removed meanwhile, or not the same extension
                    elif self.wants_more(x, prepared):
                        x.entry["needs_ok"] = str(prepared[2].get("version", ""))
                        found[0] += 1
                        self.discard(prepared)
                    else:
                        self._stage(x, prepared)
                        found[0] += 1
                except (OSError, ValueError, TypeError, AttributeError) as e:
                    problem[0] = str(e)
                    self.discard(prepared)
                self._save_index()
            step()
        step()

    def in_use(self, x):
        """Is its popup or one of its pages open?"""
        return (self.popover is not None and self.popover.x is x) or any(t.address.startswith(x.base) for t in self.tabs())

    def _switch(self):
        """Put waiting versions to use; True while some still have to wait."""
        left = False
        for x in list(self.all):
            if self.waiting(x):
                if self.in_use(x):
                    left = True
                else:
                    self.update_now(x)
        if not left:
            self._switching = 0
        return left

    def _switch_soon(self):
        if self._switch() and not self._switching:
            self._switching = GLib.timeout_add_seconds(15, self._switch)

    def _stage(self, x, prepared):
        shutil.rmtree(x.home / "next", ignore_errors=True)
        (prepared[0] / prepared[1] / "files").rename(x.home / "next")
        x.entry.pop("needs_ok", None)
        self.discard(prepared)

    def _apply_update(self, entry):
        """Swap in a waiting version. If it cannot be loaded, the old one stays."""
        home = self.root / entry["key"]
        files, new, old = home / "files", home / "next", home / "previous"
        if old.is_dir() and not files.is_dir():     # interrupted halfway last time
            old.rename(files)
        shutil.rmtree(old, ignore_errors=True)
        if not (new / "manifest.json").is_file():
            return None
        files.rename(old)
        new.rename(files)
        try:
            x = Extension(self, entry)
            entry["updated"] = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            print(f"The update of {entry.get('name')} could not be used: {e}")
            shutil.rmtree(files, ignore_errors=True)
            old.rename(files)
            return None
        shutil.rmtree(old, ignore_errors=True)
        return x

    def update_now(self, x):
        """Use a waiting version without a restart."""
        i = self.all.index(x)
        x.stop()
        x._use_filter(None)
        x = self.all[i] = self._apply_update(x.entry) or Extension(self, x.entry)
        reason = "update" if x.entry.pop("updated", None) else None
        self._save_index()
        self.refresh()
        if x.entry["enabled"]:
            x.start(reason)
            self.join_open_pages(x)

    # -- addons.mozilla.org ------------------------------------------------------------
    @staticmethod
    def store_slug(url):
        """The add-on shown at this address, if it is one."""
        m = re.match(r"https://addons\.mozilla\.org/(?:[\w-]+/)?(?:firefox|android)/addon/([^/?#]+)", url or "")
        return m and unquote(m[1])

    def from_store(self, slug):
        """The installed extension that this store page is about."""
        slug = (slug or "").lower()
        return next((x for x in self.all if slug and slug in
                     (str(x.entry.get("origin") or "").lower(), str(x.entry.get("slug") or "").lower())), None)

    def _learn_slug(self, info):
        """One added from a file is known by its id; its store page has another name."""
        names = {info.get("guid"), info.get("slug"), str(info.get("id"))}
        for x in self.all:
            if x.entry.get("origin") in names and x.entry.get("slug") != info.get("slug"):
                x.entry["slug"] = info.get("slug")
                self._save_index()
        return False

    def fetch(self, slug, done, newer_than=None):
        """Download an add-on in the background; done(prepared, error). With a
        version to beat, prepared is None when there is nothing newer."""
        def get(url, limit):
            u = urlsplit(url)
            if u.scheme != "https" or not (u.netloc + "/").endswith(("addons.mozilla.org/", ".mozilla.net/")):
                raise ApiError("The add-on site gave an unexpected address.")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": APP_NAME}), timeout=30) as r:
                raw = r.read(limit + 1)
            if len(raw) > limit:
                raise ApiError("This extension is too large.")
            return raw

        def work():
            prepared = error = None
            try:
                from urllib.parse import quote
                info = json.loads(get(f"https://addons.mozilla.org/api/v5/addons/addon/{quote(slug, safe='')}/", 5_000_000))
                GLib.idle_add(self._learn_slug, info)
                f = info["current_version"]["file"]
                if newer_than is not None and not newer(info["current_version"]["version"], newer_than):
                    GLib.idle_add(lambda: done(None, None) and False)
                    return
                raw = get(f["url"], 200_000_000)
                kind, digest = f["hash"].split(":")
                if kind != "sha256" or hashlib.sha256(raw).hexdigest() != digest:
                    raise ApiError("The download was damaged. Try again.")
                with tempfile.NamedTemporaryFile(suffix=".xpi") as tmp:
                    tmp.write(raw)
                    tmp.flush()
                    prepared = self.prepare(tmp.name, slug)
            except ApiError as e:
                error = str(e)
            except urllib.error.HTTPError as e:
                # Not on the add-on site: added from a file, and never updated.
                error = None if e.code == 404 and newer_than is not None else f"The add-on site answered with error {e.code}."
            except (OSError, ValueError, KeyError, TypeError) as e:
                error = f"It could not be downloaded. {e}"
            GLib.idle_add(lambda: done(prepared, error) and False)
        threading.Thread(target=work, daemon=True).start()

    # -- opening things ------------------------------------------------------------------
    def open_tab(self, uri, select=True):
        win = self.app.get_active_window()
        if win not in self.app.windows or win.is_private:
            win = next((w for w in reversed(self.app.windows) if not w.is_private), None)
        if not win:
            return self.app.new_window(uris=[uri]).active
        if self.popover:
            self.popover.popdown()
        return win.new_tab(uri, select=select)

    def options(self, x):
        o = x.manifest.get("options_ui") or {}
        return o.get("page") or x.manifest.get("options_page")

    def open_options(self, x):
        page = self.options(x)
        if not page:
            raise ApiError("This extension has no settings page.")
        uri = x.base + page.lstrip("/")
        found = next((t for t in self.tabs() if t.address.split("#")[0] == uri), None)
        if found:
            found.win.select(found)
            found.win.present()
        else:
            self.open_tab(uri)
