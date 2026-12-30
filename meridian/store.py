"""Everything that is saved to disk: preferences, bookmarks, history, session."""
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from gi.repository import GLib

DATA = Path(GLib.get_user_data_dir()) / "meridian"
CACHE = Path(GLib.get_user_cache_dir()) / "meridian"

ENGINES = {
    "Google": "https://www.google.com/search?q={}",
    "DuckDuckGo": "https://duckduckgo.com/?q={}",
    "Bing": "https://www.bing.com/search?q={}",
    "Ecosia": "https://www.ecosia.org/search?q={}",
    "Startpage": "https://www.startpage.com/do/search?q={}",
}

# These compositors round, border and shadow windows themselves. Doing it in the
# app as well leaves gaps between the two curves.
_DESKTOP = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
OWN_FRAME = not any(n in _DESKTOP for n in (
    "umbriel", "hyprland", "niri", "sway", "river", "wayfire", "labwc", "mango"))

DEFAULTS = {
    "prefs": {
        "engine": "Google",
        "appearance": "auto",          # auto | light | dark
        "restore_session": True,
        "smooth_scrolling": True,
        "sleep_tabs": True,
        "gopass": True,
        "update_extensions": True,
        "tint_toolbar": True,
        "own_frame": OWN_FRAME,
        "sidebar_open": True,
        "block_trackers": True,
        "prevent_tracking": True,
        "javascript": True,
        "show_favorites": True,
        "show_frequent": True,
        "show_privacy": True,
        "show_reading": True,
    },
    "extensions_checked": 0,
    "favorites": [
        {"title": "Wikipedia", "url": "https://www.wikipedia.org/"},
        {"title": "YouTube", "url": "https://www.youtube.com/"},
        {"title": "GitHub", "url": "https://github.com/"},
        {"title": "Reddit", "url": "https://www.reddit.com/"},
        {"title": "Apple", "url": "https://www.apple.com/"},
        {"title": "WebKit", "url": "https://webkit.org/"},
    ],
    "pins": [],
    "bookmarks": [],
    "reading": [],
    "session": [],
}


def host_of(url):
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.icons = CACHE / "icons"
        self.icons.mkdir(exist_ok=True)
        self.path = DATA / "state.json"
        self.listeners = []
        self._save_id = 0
        saved = {}
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            # Keep a damaged file for recovery instead of overwriting it.
            os.replace(self.path, self.path.with_suffix(".damaged.json"))
        self.data = {k: saved.get(k, v) for k, v in DEFAULTS.items()}
        self.data["prefs"] = {**DEFAULTS["prefs"], **saved.get("prefs", {})}
        self.db = sqlite3.connect(DATA / "history.db")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pages("
            "url TEXT PRIMARY KEY, title TEXT, visits INTEGER, last REAL)")
        self.db.commit()

    # -- preferences and lists ------------------------------------------------
    def pref(self, key):
        return self.data["prefs"][key]

    def set_pref(self, key, value):
        if self.data["prefs"].get(key) != value:
            self.data["prefs"][key] = value
            self.changed()

    def has(self, kind, url):
        return any(x["url"] == url for x in self.data[kind])

    def add(self, kind, url, title):
        if url and not self.has(kind, url):
            self.data[kind].append(
                {"title": title or host_of(url) or url, "url": url})
            self.changed()

    def remove(self, kind, url):
        self.data[kind] = [x for x in self.data[kind] if x["url"] != url]
        self.changed()

    def changed(self):
        self.save_soon()
        for fn in list(self.listeners):
            fn()

    def save_soon(self):
        if not self._save_id:
            self._save_id = GLib.timeout_add(600, self.save)

    def save(self):
        if self._save_id:
            GLib.source_remove(self._save_id)
            self._save_id = 0
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        return False

    # -- history --------------------------------------------------------------
    def visit(self, url, title):
        if not url.startswith(("http://", "https://")):
            return
        self.db.execute(
            "INSERT INTO pages VALUES(?,?,1,?) ON CONFLICT(url) DO UPDATE SET "
            "visits=visits+1, last=excluded.last, "
            "title=CASE WHEN excluded.title='' THEN title ELSE excluded.title END",
            (url, title or "", time.time()))
        self.db.commit()

    def retitle(self, url, title):
        self.db.execute("UPDATE pages SET title=? WHERE url=?", (title, url))
        self.db.commit()

    def history(self, text="", limit=300, order="last"):
        esc = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        by = "last" if order == "last" else "visits"
        return self.db.execute(
            "SELECT url,title,visits,last FROM pages WHERE url LIKE ? ESCAPE '\\' "
            f"OR title LIKE ? ESCAPE '\\' ORDER BY {by} DESC LIMIT ?",
            (f"%{esc}%", f"%{esc}%", limit)).fetchall()

    def forget(self, url):
        self.db.execute("DELETE FROM pages WHERE url=?", (url,))
        self.db.commit()

    def clear_history(self):
        self.db.execute("DELETE FROM pages")
        self.db.commit()
        for f in self.icons.glob("*.png"):
            f.unlink()
        self.changed()

    def frequent(self, limit=6):
        """Most visited page per site, leaving out existing favourites."""
        skip = {host_of(f["url"]) for f in self.data["favorites"]}
        out = []
        for url, title, _visits, _last in self.history(limit=200, order="visits"):
            host = host_of(url)
            if host and host not in skip:
                skip.add(host)
                out.append({"url": url, "title": title or host})
                if len(out) == limit:
                    break
        return out

    # -- favicons -------------------------------------------------------------
    def icon_path(self, url):
        host = "".join(c if c.isalnum() or c in ".-" else "_" for c in host_of(url))
        return self.icons / f"{host[:200]}.png" if host else None

    # -- the address field ----------------------------------------------------
    def search_url(self, text):
        engine = ENGINES.get(self.pref("engine"), ENGINES["Google"])
        return engine.format(quote_plus(text))

    def resolve(self, text):
        """Turn what was typed into a URL: an address if it looks like one,
        otherwise a search."""
        text = text.strip()
        if not text:
            return None
        low = text.lower()
        if low.startswith(("http://", "https://", "file://", "about:", "data:")):
            return text
        if text.startswith("/") and os.path.exists(text):
            return GLib.filename_to_uri(text, None)
        if " " not in text and not low.startswith("javascript:"):
            try:
                parts = urlsplit("//" + text)
                host, _port = parts.hostname or "", parts.port
            except ValueError:
                return self.search_url(text)
            labels = host.split(".")
            is_ip = ":" in host or (
                len(labels) == 4 and all(x.isdigit() and int(x) < 256 for x in labels))
            if host == "localhost" or host.endswith(".localhost") or is_ip:
                return "http://" + text
            if (len(labels) > 1 and all(labels) and "@" not in text
                    and len(labels[-1]) > 1 and not labels[-1].isdigit()):
                return "https://" + text
        return self.search_url(text)
