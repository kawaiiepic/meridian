# Meridian

A Safari-styled web browser for Linux. The interface is written from scratch in
Python and GTK 4; pages are rendered by WebKit (WebKitGTK 6.0). No Chromium.

![Meridian](data/screenshot.png)

    ./meridian-browser              # run
    ./meridian-browser example.com  # open a page
    ./install.sh                    # add to the app menu (--remove to undo)

Needs Python 3.11+, PyGObject, GTK 4.16+ and WebKitGTK 6.0. SF Pro is used if installed.
Some videos need `gst-libav`. Packages can use `make install DESTDIR=... PREFIX=/usr`.

Meridian is a hobby project and has not had a security review. It is not made by or
connected to Apple; Safari is a trademark of Apple Inc.

| Shortcut | Action | Shortcut | Action |
|---|---|---|---|
| Ctrl+T / W | New / close tab | Ctrl+Shift+L | Sidebar |
| Ctrl+Shift+T | Reopen closed tab | Ctrl+Shift+\\ | Tab overview |
| Ctrl+L | Address field | Ctrl+Alt+R | Reader |
| Ctrl+N / Shift+N | Window / private window | Ctrl+D / Shift+D | Bookmark / Reading List |
| Ctrl+F | Find on page | Ctrl+Y | History |
| Ctrl+J | Downloads | F12 | Web Inspector |
| Ctrl+, | Settings | Ctrl+1…9 | Jump to a tab |
| Ctrl+Shift+] | Picture in Picture | Ctrl+Shift+K | Logins from gopass |

Tabs live in the sidebar. Right-click a tab and choose **Pin to Sidebar** to turn it
into a tile at the top; right-click a tile to move or unpin it.

Drag a tab out of the sidebar to give it a window of its own, or into the sidebar of
another window. The page is not reloaded.

When another tab plays something, its controls appear at the bottom of the sidebar.
Hover to see every card.

**Picture in Picture** is in the address field while a video plays, and on media cards. The
page moves to the small window with its video, so it cannot be used meanwhile. Videos inside
frames, as when embedded from another site, are not found. Wayland leaves it to your compositor to keep the window on
top: its title is `Picture-in-Picture`.

Tabs you have not looked at for 15 minutes are put to sleep to free their memory, and
load again when you select them. Pinned tabs, and tabs that play something, use the
camera or hold something you typed, stay awake. You can turn this off in Settings.

If Meridian crashes, `~/.cache/meridian/crash.log` says where, once you have opened it
again. The log stays on your computer. It can contain messages from websites, so read it
before sharing it.

## Logins from gopass

If [gopass](https://www.gopass.pw) is installed, logins for the site appear below its login fields
(click one, or use the arrow keys and Enter). Typing a user name narrows them down. The key in the address field lists the entries
named after the site, such as `websites/example.com/me`. Click one to fill it in, one-time codes
included, or copy its password. Entries with other names can be searched, and are only filled
after asking. **Save Login From This Page** adds what you typed to the store. Logins in frames
are not filled. Settings → Privacy turns this off.

## Extensions

Open an add-on on addons.mozilla.org and press **Add to Meridian**, or use the puzzle
button. Settings → Extensions also takes `.xpi` files. Only Firefox extensions are supported.
Manifest V2 and V3 both work. Extensions do not run in private windows.

Add-ons from addons.mozilla.org (and `.xpi` files it also lists) are checked daily. New
versions take over at once, also in open pages, unless the extension's own page or popup is
open. One that wants more access waits for approval in Settings → Extensions.

Extensions can talk to helper programs (native messaging). They are found where Firefox looks,
for example `~/.mozilla/native-messaging-hosts/<name>.json`, and only run for the extensions that
file lists. If an extension's shortcut is already used by Meridian, it gets Alt in place of Shift.

WebKitGTK has no extension support, so the API is implemented here. Not available:
blocking `webRequest`, `cookies`, `userScripts`, proxies, side panels,
offscreen documents, and direct access to the background page (`getBackgroundPage`).
Of `declarativeNetRequest`, redirects and header changes are skipped.

The page-menu button at the left of the address field holds everything else.

Data lives in `~/.local/share/meridian` and `~/.cache/meridian`.

| File | Contents |
|---|---|
| `meridian/app.py` | Application, shared WebKit session, settings, shortcuts |
| `meridian/window.py` | Toolbar, sidebar with tabs and pins, downloads panel, start page, overview |
| `meridian/sleep.py`, `meridian/crashlog.py` | Putting unused tabs to sleep, the log |
| `meridian/engine.py` | Works around a crash in WebKit |
| `meridian/tab.py` | A tab and its web view, downloads |
| `meridian/tabdrag.py`, `meridian/pip.py` | Pulling tabs out, Picture in Picture |
| `meridian/gopass.py` | Logins from gopass |
| `meridian/media.py` | Media cards and the scripts that watch for playback |
| `meridian/extensions.py` | Installing and running extensions |
| `meridian/extension_api.js`, `extension_calls.py` | The `browser.*` API: the extension's side and ours |
| `meridian/extension_ui.py` | Extension buttons, popups, settings |
| `meridian/native.py` | Helper programs of extensions |
| `meridian/content_rules.py` | Blocking rules to WebKit content filters |
| `meridian/pages.py` | Error pages, Reader, tracker list |
| `meridian/store.py` | Bookmarks, history, session, address parsing |
| `meridian/widgets.py`, `style.css` | Icons, small widgets, all styling |

## License

MIT, see [LICENSE](LICENSE).
