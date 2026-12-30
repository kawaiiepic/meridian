"""Logins from gopass, the password manager: filling, copying and saving them.

Only the names of entries are ever listed. One is decrypted when it is picked, which
may bring up the usual passphrase prompt. Secrets are never logged, stored or put on a
command line, and a page only gets one after a click on a login, if it is still the
same site.
"""
import json
import re
import shutil
import time
from urllib.parse import urlsplit

from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Soup, WebKit

from . import engine
from .widgets import Icon, box, clear, icon_button, label

WORLD = "meridian"
CLEAR_AFTER = 45        # seconds a copied password stays on the clipboard

# Finds the fields of a login form. Runs in an isolated world, so that the page can
# not replace any of the functions used here.
FIELDS_JS = r"""
const inputs = [];
(function walk(root) {
  for (const e of root.querySelectorAll('*')) {
    if (e instanceof HTMLInputElement) inputs.push(e);
    if (e.shadowRoot) walk(e.shadowRoot);
  }
})(document);
const usable = inputs.filter(e => {
  const r = e.getBoundingClientRect();
  return !e.disabled && !e.readOnly && r.width > 8 && r.height > 8
    && e.checkVisibility({opacityProperty: true, visibilityProperty: true});
});
const auto = e => (e.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/);
const hint = e => [e.name, e.id, e.placeholder, e.getAttribute('aria-label')].join(' ');
const texty = e => ['text', 'email', 'tel', 'number'].includes(e.type);
const isCode = e => (texty(e) || e.type === 'password') && (auto(e).includes('one-time-code')
  || /\b(otp|totp|2fa|mfa)|one.?time|(verification|security|auth\w*).?code/i.test(hint(e)));
const code = usable.find(isCode) || null;
const passwords = usable.filter(e => e.type === 'password' && e !== code);
const here = document.activeElement && document.activeElement.form;
const password = passwords.find(e => auto(e).includes('current-password'))
  || passwords.find(e => here && e.form === here && !auto(e).includes('new-password'))
  || passwords.find(e => !auto(e).includes('new-password')) || null;
const names = usable.filter(e => texty(e) && e !== code);
let user = names.find(e => auto(e).includes('username') && (!password || e.form === password.form));
if (!user && password) {
  const before = names.filter(e => e.form === password.form
    && e.compareDocumentPosition(password) & Node.DOCUMENT_POSITION_FOLLOWING);
  user = before[before.length - 1];
}
if (!user && !password)
  user = names.find(e => auto(e).includes('email')) || names.find(e => /user|login|e-?mail|account/i.test(hint(e))
    && !/search|subscri|newsletter/i.test(hint(e) + (e.form ? e.form.className + e.form.id : '')));
"""

# Tells when a login field is being used, and where it is. What is typed is only passed on
# for user names, to narrow the list; never for passwords. Logins are offered below
# the field by us rather than in the page, which never learns their names.
FOCUS_JS = r"""
(() => {
  const find = () => {""" + FIELDS_JS + r"""
    return {user, password, code}; };
  let shown = false;
  const post = o => { shown = !!o; window.webkit.messageHandlers.login.postMessage(JSON.stringify(o)); };
  const hide = () => shown && post(null);
  const offer = e => {
    const field = e.composedPath()[0];
    if (!(field instanceof HTMLInputElement) || globalThis.meridianFilling) return;
    if (field.value && (field.type === 'password' || field.value === globalThis.meridianFilled)) return hide();
    const {user, password, code} = find();
    if (field !== user && (field.value || field !== password && field !== code)) return hide();
    const r = field.getBoundingClientRect(), v = visualViewport;
    post({typed: field === user ? field.value : '', x: (r.x - v.offsetLeft) * v.scale, y: (r.y - v.offsetTop) * v.scale,
          width: r.width * v.scale, height: r.height * v.scale});
  };
  addEventListener('focusin', offer, true);
  addEventListener('click', offer, true);
  addEventListener('input', offer, true);
  addEventListener('focusout', hide, true);
  addEventListener('scroll', hide, true);
  addEventListener('resize', hide);
  addEventListener('pagehide', hide);
})();"""

LOOK_JS = FIELDS_JS + """
return JSON.stringify({origin: location.origin, user: !!user, password: !!password, code: !!code});"""

FILL_JS = FIELDS_JS + """
if (location.origin !== origin) return 'moved';
const set = (e, text) => {
  globalThis.meridianFilling = true;
  globalThis.meridianFilled = text;
  try {
    e.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, text);
    e.dispatchEvent(new InputEvent('input', {bubbles: true, composed: true, inputType: 'insertText'}));
    e.dispatchEvent(new Event('change', {bubbles: true}));
  } finally { globalThis.meridianFilling = false; }
};
const done = [];
if (user && name) { set(user, name); done.push('user'); }
if (password && secret) { set(password, secret); done.push('password'); }
if (code && token) { set(code, token); done.push('code'); }
return done.join(' ');"""

READ_JS = FIELDS_JS + """
const typed = passwords.find(e => e.value);
const before = typed && names.filter(e => e.value && e.form === typed.form);
return JSON.stringify({origin: location.origin, password: typed ? typed.value : '',
  user: user && user.value || (before && before.length ? before[before.length - 1].value : '')});"""


def installed():
    return bool(shutil.which("gopass"))


# -- talking to gopass ------------------------------------------------------------
def run(args, done, text=None):
    """Calls done(output, error); exactly one of them is None."""
    flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
    if text is not None:
        flags |= Gio.SubprocessFlags.STDIN_PIPE
    launcher = Gio.SubprocessLauncher.new(flags)
    launcher.setenv("GOPASS_NO_NOTIFY", "true", True)
    launcher.setenv("NO_COLOR", "true", True)
    try:
        process = launcher.spawnv(["gopass", *args])
    except GLib.Error as e:
        done(None, e.message)
        return

    def finished(p, res):
        try:
            _ok, out, err = p.communicate_finish(res)
        except GLib.Error as e:
            done(None, e.message)
            return
        out, err = (b.get_data() or b"" if b else b"" for b in (out, err))
        if p.get_successful():
            done(out.decode("utf-8", "replace"), None)
        else:
            lines = [x.strip() for x in err.decode("utf-8", "replace").splitlines() if x.strip()]
            done(None, lines[-1].removeprefix("Error: ") if lines else "gopass failed")
    process.communicate_async(GLib.Bytes.new(text.encode()) if text is not None else None, None, finished)


def names(done):
    run(["ls", "--flat"], lambda out, error: done(
        None if error else [n for n in out.splitlines() if n.strip()], error))


def parse(text):
    """(password, {key: value}, has a one-time code) of a decrypted entry."""
    first, _, rest = text.partition("\n")
    keys = {}
    for line in rest.splitlines():
        k, sep, v = line.partition(":")
        if sep and v.strip():
            keys.setdefault(k.strip().lower(), v.strip().strip('"\''))
    return first.rstrip("\r"), keys, "otpauth" in keys or "totp" in keys or "otpauth://" in text


def user_of(name, host, keys):
    for k in ("login", "username", "user", "email", "e-mail"):
        if keys.get(k):
            return keys[k]
    # Often the entry is called …/example.com/someone.
    parts = name.split("/")
    for i, part in enumerate(parts[:-1]):
        if belongs(part, host):
            return parts[-1]
    return ""


# -- which entries are for which site --------------------------------------------------
def belongs(part, host):
    """Whether a folder or entry called `part` is meant for the site `host`."""
    part, host = part.lower().strip().removeprefix("www."), host.lower().removeprefix("www.")
    part = re.sub(r":\d+$", "", part)
    if part == host:
        return True
    if "." not in part or not host.endswith("." + part):
        return False
    try:        # "co.uk" or "github.io" is not one site
        return not Soup.tld_domain_is_public_suffix(part)
    except GLib.Error:
        return False


def matches(entries, host):
    def rank(name):
        exact = any(p.lower().removeprefix("www.") == host.removeprefix("www.") for p in name.split("/"))
        return not exact, name.lower()
    return sorted((n for n in entries if any(belongs(p, host) for p in n.split("/"))), key=rank)


def starting(entries, host, typed):
    """Those that `typed` may be the beginning of. An entry named only after the site
    does not tell its user name, so it stays."""
    typed, found = typed.strip().lower(), []
    for name in entries:
        parts = name.lower().split("/")
        last = max(i for i, p in enumerate(parts) if belongs(p, host))
        after = parts[last + 1:]
        if not after or any(p.startswith(typed) for p in after):
            found.append(name)
    return found


# -- the page ------------------------------------------------------------------------
def ask_page(tab, script, done, **args):
    def finished(view, res):
        try:
            answer = engine.text(view.call_async_javascript_function_finish(res))
        except GLib.Error:
            answer = ""
        if not tab.closed:
            done(answer)
    tab.view.call_async_javascript_function(
        script, -1, GLib.Variant("a{sv}", {k: GLib.Variant("s", v) for k, v in args.items()}),
        WORLD, None, None, finished)


def site(tab):
    """Scheme, host and origin of the page really shown, or None if logins make no sense there."""
    if tab.error_for or tab.pending or not tab.address:
        return None
    u = urlsplit(tab.view.get_uri() or "")
    return u if u.scheme in ("http", "https") and u.hostname else None


def is_private_connection(tab, u):
    if u.hostname in ("localhost", "127.0.0.1", "::1"):
        return True
    ok, _cert, errors = tab.view.get_tls_info()
    return u.scheme == "https" and ok and not errors


def fill(tab, name, sure=False):
    u, win = site(tab), tab.win
    if not u:
        return
    doubts = []
    if not any(belongs(p, u.hostname) for p in name.split("/")):
        doubts.append(f"“{name}” is not named after this site.")
    if not is_private_connection(tab, u):
        doubts.append("The connection to this site is not secure, so others could read what you send.")
    if doubts and not sure:
        def answered(dlg, res):
            try:
                if dlg.choose_finish(res) == 1 and not tab.closed and site(tab) and site(tab).netloc == u.netloc:
                    fill(tab, name, sure=True)
            except GLib.Error:
                pass
        Gtk.AlertDialog(message=f"Fill this login on “{u.netloc}”?", detail="\n\n".join(doubts),
                        buttons=["Cancel", "Fill"], cancel_button=0, default_button=0).choose(win, None, answered)
        return

    def looked(answer):
        found = json.loads(answer) if answer else {}
        if not (found.get("user") or found.get("password") or found.get("code")):
            win.toast("No login fields found on this page")
            return
        origin = found["origin"]
        if urlsplit(origin).netloc != u.netloc:
            return

        def put(user="", secret="", token=""):
            def filled(answer):
                if answer == "moved":
                    tab.win.toast("Not filled: the page has changed")
                elif answer:
                    tab.edited = True       # not to be put to sleep now
                    if tab.win.active is tab and not tab.pip:
                        tab.view.grab_focus()
                else:
                    tab.win.toast("This login has nothing for the fields on this page")
            if not tab.closed:
                ask_page(tab, FILL_JS, filled, origin=origin, name=user, secret=secret, token=token)

        def shown(text, error):
            if error:
                tab.win.toast(f"gopass: {error}")
                return
            secret, keys, has_code = parse(text)
            user = user_of(name, u.hostname, keys)
            if found["code"] and has_code:
                run(["otp", "-o", "--", name], lambda out, err: put(user, secret, (out or "").strip()))
            else:
                put(user, secret)
        run(["show", "-u", "-n", "--nosync", "--", name], shown)
    ask_page(tab, LOOK_JS, looked)


def copy(win, name, code=False):
    def got(text, error):
        if error:
            win.toast(f"gopass: {error}")
            return
        secret = text.strip() if code else parse(text)[0]
        if not secret:
            win.toast("This entry has no password")
            return
        clipboard = win.get_clipboard()
        # Clipboard managers leave out what carries this mark.
        provider = Gdk.ContentProvider.new_union([
            Gdk.ContentProvider.new_for_bytes("x-kde-passwordManagerHint", GLib.Bytes.new(b"secret")),
            Gdk.ContentProvider.new_for_value(secret)])
        clipboard.set_content(provider)

        def forget():
            if clipboard.get_content() is provider:
                clipboard.set_content(None)
            return False
        GLib.timeout_add_seconds(CLEAR_AFTER, forget)
        win.toast(f"{'Code' if code else 'Password'} copied for {CLEAR_AFTER} seconds")
    run(["otp", "-o", "--", name] if code else ["show", "-u", "-n", "--nosync", "--", name], got)


class Offer(Gtk.Popover):
    """Logins for this site, right below the field they are for. Typing goes on in the page."""
    __gtype_name__ = "MeridianLoginOffer"

    def __init__(self, win):
        super().__init__(has_arrow=False, autohide=False, can_focus=False, position=Gtk.PositionType.BOTTOM,
                         halign=Gtk.Align.START, css_classes=["logins", "offer"])
        self.win, self.tab, self.names, self.picked, self.since, self.turn = win, None, [], -1, 0, 0
        self.known = None       # (when, all entry names)
        self.rows = box(vertical=True, spacing=1)
        self.set_child(self.rows)
        self.set_parent(win.pages)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        win.add_controller(keys)
        win.connect("notify::is-active", lambda *_: win.is_active() or self.hide_now())

    def hide_now(self):
        self.turn += 1          # also forgets a list still being fetched
        self.popdown()

    def field(self, tab, place):
        """A message from FOCUS_JS."""
        win = self.win
        self.turn += 1
        if not (place and win.store.pref("gopass") and installed() and win.is_active()
                and tab is win.active and not tab.pip and site(tab)):
            self.popdown()
            return
        turn, host = self.turn, site(tab).hostname

        def listed(entries, _error):
            u = site(tab)
            if turn != self.turn or tab.closed or tab is not win.active or not u or u.hostname != host:
                return
            if found := starting(matches(entries or [], host), host, place.get("typed", ""))[:6]:
                self._show(tab, place, found)
            else:
                self.popdown()
        def fetched(entries, error):
            self.known = (time.monotonic(), entries) if entries else None
            listed(entries, error)

        # Not asked for again with every letter.
        if self.known and place.get("typed") and time.monotonic() - self.known[0] < 30:
            listed(self.known[1], None)
        else:
            names(fetched)

    def _show(self, tab, place, found):
        zoom = tab.view.get_zoom_level()
        ok, p = tab.view.compute_point(self.win.pages, Graphene.Point().init(place["x"] * zoom, place["y"] * zoom))
        if not ok:
            return
        if not self.get_visible():
            self.since = time.monotonic()
        self.tab, self.names, self.picked = tab, found, -1
        clear(self.rows)
        for n in found:
            folder, _, last = n.rpartition("/")
            b = Gtk.Button(css_classes=["item"], can_focus=False, focus_on_click=False,
                           child=box(Icon("key", 16), box(label(last), label(folder, css=("dim", "small")),
                                                          vertical=True), spacing=9))
            b.connect("clicked", lambda _b, n=n: self._pick(n))
            self.rows.append(b)
        self.rows.set_size_request(max(200, min(int(place["width"] * zoom) - 10, 360)), -1)
        r = Gdk.Rectangle()
        r.x, r.y = int(p.x), int(p.y)
        r.width, r.height = 1, max(1, int(place["height"] * zoom) + 3)
        self.set_pointing_to(r)
        self.popup()

    def _pick(self, name):
        # Not a click that was meant for something the list just covered.
        if time.monotonic() - self.since < .3:
            return
        self.hide_now()
        fill(self.tab, name)

    def _key(self, _c, key, _code, mods):
        if not self.get_visible() or mods & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if key == Gdk.KEY_Escape:
            self.hide_now()
        elif key in (Gdk.KEY_Down, Gdk.KEY_Up):
            step = 1 if key == Gdk.KEY_Down else -1
            self.picked = (max(self.picked, 0 if step < 0 else -1) + step) % len(self.names)
            row, i = self.rows.get_first_child(), 0
            while row:
                (row.add_css_class if i == self.picked else row.remove_css_class)("picked")
                row, i = row.get_next_sibling(), i + 1
        elif key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.picked >= 0:
            self._pick(self.names[self.picked])
        else:
            return False
        return True


# -- the key button and its popover ------------------------------------------------------
class Logins(Gtk.Popover):
    __gtype_name__ = "MeridianLogins"

    def __init__(self, win):
        super().__init__(has_arrow=False, css_classes=["logins"])
        self.win, self.tab, self.entries = win, None, []
        self.title = label(css=("loginstitle",), hexpand=True)
        self.search = Gtk.Entry(placeholder_text="Search all logins", hexpand=True)
        self.search.connect("changed", lambda *_: self._fill())
        self.search.connect("activate", lambda *_: self._first())
        self.rows = box(vertical=True, spacing=1)
        self.scroll = Gtk.ScrolledWindow(child=self.rows, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_height=True, max_content_height=320)
        self.message = label(css=("dim", "small"), ellipsize=False, wrap=True, max_width_chars=38)
        self.keep = Gtk.Button(label="Save Login From This Page…", css_classes=["text"], halign=Gtk.Align.START)
        self.keep.connect("clicked", lambda *_: self._read_page())
        pick = box(self.title, self.search, self.scroll, self.message, self.keep, vertical=True, spacing=7)

        self.name = Gtk.Entry()
        self.user = Gtk.Entry()
        self.secret = Gtk.PasswordEntry(show_peek_icon=True)
        form = box(label("Save Login", css=("loginstitle",)), vertical=True, spacing=6)
        for text, entry in (("Name in gopass", self.name), ("User name", self.user), ("Password", self.secret)):
            entry.update_property([Gtk.AccessibleProperty.LABEL], [text])
            entry.connect("activate", lambda *_: self._save())
            form.append(label(text, css=("dim", "small")))
            form.append(entry)
        cancel = Gtk.Button(label="Cancel", css_classes=["text"])
        cancel.connect("clicked", lambda *_: self._page("pick"))
        self.save_btn = Gtk.Button(label="Save", css_classes=["text"])
        self.save_btn.connect("clicked", lambda *_: self._save())
        self.problem = label(css=("dim", "small"), ellipsize=False, wrap=True, max_width_chars=38, visible=False)
        form.append(self.problem)
        form.append(box(cancel, self.save_btn, spacing=8, halign=Gtk.Align.END, margin_top=4))

        self.stack = Gtk.Stack(vhomogeneous=False, width_request=300)
        self.stack.add_named(pick, "pick")
        self.stack.add_named(form, "save")
        self.set_child(self.stack)
        self.connect("map", lambda *_: self._open())
        self.connect("closed", lambda *_: self._forget())

    def _forget(self):
        self.secret.set_text("")
        self.user.set_text("")

    def _page(self, name):
        self.stack.set_visible_child_name(name)
        self.problem.set_visible(False)
        if name == "pick":
            self._forget()

    def _open(self):
        self.tab = self.win.active
        u = site(self.tab)
        self._page("pick")
        self.title.set_label(f"Logins for {u.hostname}" if u else "Logins")
        self.keep.set_visible(bool(u))
        self.search.set_text("")
        self._fill()
        self.search.grab_focus()

        def listed(entries, error):
            self.error = error
            self.entries = entries or []
            self._fill()
        names(listed)

    error = None

    def _shown(self):
        words = self.search.get_text().lower().split()
        if words:
            return [n for n in self.entries if all(w in n.lower() for w in words)][:60]
        u = site(self.tab) if self.tab else None
        return matches(self.entries, u.hostname) if u else []

    def _fill(self):
        clear(self.rows)
        found = self._shown()
        for n in found:
            folder, _, last = n.rpartition("/")
            go = Gtk.Button(css_classes=["item"], hexpand=True, tooltip_text=f"Fill {n}",
                            child=box(label(last), label(folder, css=("dim", "small")), vertical=True))
            go.connect("clicked", lambda _b, n=n: self._pick(n))
            self.rows.append(box(
                go, icon_button("copy", "Copy password", lambda n=n: self._copy(n), size=15),
                icon_button("clock", "Copy one-time code", lambda n=n: self._copy(n, True), size=15),
                css=("login",)))
        self.scroll.set_visible(bool(found))
        text = ""
        if self.error:
            text = f"gopass: {self.error}"
        elif not found:
            text = "Nothing found." if self.search.get_text().strip() else "No login is named after this site."
        self.message.set_label(text)
        self.message.set_visible(bool(text))

    def _first(self):
        if found := self._shown():
            self._pick(found[0])

    def _pick(self, name):
        self.popdown()
        if self.tab and not self.tab.closed:
            fill(self.tab, name)

    def _copy(self, name, code=False):
        self.popdown()
        copy(self.win, name, code)

    # -- saving
    def _read_page(self):
        u, tab = site(self.tab), self.tab
        if not u:
            return

        def read(answer):
            got = json.loads(answer) if answer else {}
            if not self.get_mapped() or urlsplit(got.get("origin", "")).netloc != u.netloc:
                return
            user = got["user"]
            self._page("save")
            self.user.set_text(user)
            self.secret.set_text(got["password"])
            host = u.hostname.removeprefix("www.")
            safe = re.sub(r"[/\\\s]+", "-", user).strip(".-") or "login"
            self.name.set_text(f"websites/{host}/{safe}")
            (self.save_btn if got["password"] else self.secret).grab_focus()
        ask_page(tab, READ_JS, read)

    def _complain(self, text):
        self.problem.set_label(text)
        self.problem.set_visible(True)
        self.save_btn.set_sensitive(True)

    def _save(self):
        name, user, secret = self.name.get_text().strip().strip("/"), self.user.get_text().strip(), self.secret.get_text()
        if not name or name.startswith("-") or ".." in name.split("/") or not secret:
            self._complain("A name and a password are needed.")
            return
        self.save_btn.set_sensitive(False)

        def listed(entries, error):
            if error:
                self._complain(f"gopass: {error}")
            elif name in entries:
                self._complain("There already is an entry with this name.")
            else:
                run(["insert", "-m", "--", name], saved, f"{secret}\n" + (f"username: {user}\n" if user else ""))

        def saved(_out, error):
            self.save_btn.set_sensitive(True)
            if error:
                self._complain(f"gopass: {error}")
                return
            self.popdown()
            self.win.toast(f"Saved as {name}")
        names(listed)
