/* The browser.* / chrome.* API as extensions see it. Everything is a message to
   extensions.py; events come back as answers to a waiting "poll" message, which
   reaches every frame, not just the top one. CFG is filled in per extension. */
(CFG => {
  if (globalThis.browser && globalThis.browser.runtime && globalThis.browser.runtime.id) return;
  const bridge = globalThis.webkit && webkit.messageHandlers[CFG.handler];
  if (!bridge) return;
  const page = CFG.kind === 'page', manifest = CFG.manifest, v3 = manifest.manifest_version === 3;
  const {parse, stringify} = JSON, post = bridge.postMessage.bind(bridge);
  const ctx = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  let lastError = null, polling = false, count = 0, popupOpen = false;

  const call = (method, args = []) => post(stringify({t: CFG.token, c: ctx, m: method, a: args})).then(s => {
    const r = parse(s);
    if (r.e) throw new Error(r.e);
    return r.v;
  });
  const settle = (promise, cb) => {
    if (!cb) return promise;
    promise.then(v => cb(v), e => {
      lastError = {message: e.message};
      try { cb(); } finally { lastError = null; }
    });
  };
  const split = args => [args, typeof args[args.length - 1] === 'function' ? args.pop() : null];
  const api = method => (...a) => { const [args, cb] = split(a); return settle(call(method, args), cb); };
  const apis = (ns, names) => Object.fromEntries(names.split(' ').map(n => [n, api(ns + '.' + n)]));

  // -- events
  const events = {};
  const event = name => {
    const ls = new Set();
    const ev = {
      addListener(fn) { ls.add(fn); setTimeout(poll, 0); },
      removeListener(fn) { ls.delete(fn); }, hasListener: fn => ls.has(fn), hasListeners: () => ls.size > 0};
    if (name) events[name] = ls;
    return [ev, ls];
  };
  const evs = (ns, names) => Object.fromEntries(names.split(' ').map(n => [n, event(ns + '.' + n)[0]]));
  const fire = (ls, args) => { for (const l of [...ls]) try { l(...args); } catch (e) { console.error(e); } };

  // -- messages
  const [onMessage, messageLs] = event('runtime.onMessage');
  const receive = ({mid, msg, sender}) => {
    let done = false, waiting = 0;
    const answer = (how, v) => { if (!done) { done = true; call('reply', [mid, how, v]); } };
    const silent = () => { if (!waiting) answer('none', messageLs.size > 0); };
    for (const l of [...messageLs]) {
      let r;
      try { r = l(msg, sender, v => answer('value', v)); } catch (e) { console.error(e); continue; }
      if (r === true) waiting++;
      else if (r && typeof r.then === 'function') {
        waiting++;
        r.then(v => { waiting--; v === undefined ? silent() : answer('value', v); },
               e => answer('error', String(e && e.message || e)));
      }
    }
    silent();
  };
  const sendMessage = (...a) => {
    const [args, cb] = split(a);
    if (args.length > 2 || (args.length === 2 && args[0] === CFG.id)) {
      if (args.shift() !== CFG.id)
        return settle(Promise.reject(new Error('Could not establish connection. Receiving end does not exist.')), cb);
    }
    return settle(call('send', [args[0]]), cb);
  };

  // -- ports
  const ports = {}, [onConnect, connectLs] = event('runtime.onConnect');
  const makePort = (pid, name, sender) => {
    const [message, ms] = event(), [closed, cs] = event();
    const port = {name, sender, error: null, onMessage: message, onDisconnect: closed,
      postMessage(m) { if (!ports[pid]) throw new Error('Attempting to use a disconnected port object'); call('port.post', [pid, m]); },
      disconnect() { if (ports[pid]) { delete ports[pid]; call('port.close', [pid]); } }};
    ports[pid] = {port, ms, cs};
    return port;
  };
  const connect = (tab, info = {}) => {
    const pid = ctx + ':' + ++count, port = makePort(pid, info.name || '');
    call('port.open', [pid, info.name || '', tab === undefined ? null : tab, info.frameId ?? null]);
    setTimeout(poll, 0);
    return port;
  };

  // -- CSS put in by scripting.insertCSS
  const sheets = {};
  const css = (text, on) => {
    if (on && !sheets[text]) {
      const s = sheets[text] = new CSSStyleSheet();
      s.replaceSync(text);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, s];
    } else if (!on && sheets[text]) {
      document.adoptedStyleSheets = [...document.adoptedStyleSheets].filter(s => s !== sheets[text]);
      delete sheets[text];
    }
  };
  if (!page) globalThis.__meridianCSS = css;

  const internal = {
    message: receive,
    css: ({text, on}) => css(text, on),
    exec: ({source}) => { try { (0, eval)(source); } catch (e) { console.error(e); } },
    'port.open': ({pid, name, sender}) => {
      if (!connectLs.size) return call('port.close', [pid]);
      fire(connectLs, [makePort(pid, name, sender)]);
    },
    popup: ({on}) => { popupOpen = on; },
    'port.message': ({pid, msg}) => { const p = ports[pid]; if (p) fire(p.ms, [msg, p.port]); },
    'port.closed': ({pid, error}) => {
      const p = ports[pid];
      if (!p) return;
      delete ports[pid];
      lastError = error ? {message: error} : null;
      p.port.error = lastError;
      try { fire(p.cs, [p.port]); } finally { lastError = null; }
    }};
  async function poll() {
    if (polling) return;
    polling = true;
    try {
      for (;;) for (const {n, a} of await call('poll')) {
        if (internal[n]) internal[n](a);
        else if (events[n]) fire(events[n], a);
      }
    } catch (e) { polling = false; }     // switched off, or this page is going away
  }
  const hello = () => call('hello', [location.href, globalThis.top === globalThis]);
  hello();
  addEventListener('pagehide', () => call('bye'));
  addEventListener('pageshow', e => { if (e.persisted) { hello(); setTimeout(poll, 50); } });
  addEventListener('DOMContentLoaded', () => setTimeout(poll, 0));

  // -- the API itself
  const area = name => {
    const [onChanged, ls] = event('storage.' + name);
    const f = method => (...a) => { const [args, cb] = split(a); return settle(call('storage.' + method, [name, ...args]), cb); };
    return {get: f('get'), set: f('set'), remove: f('remove'), clear: f('clear'), getKeys: f('getKeys'),
            getBytesInUse: f('getBytesInUse'), setAccessLevel: f('setAccessLevel'), onChanged,
            QUOTA_BYTES: 10485760, QUOTA_BYTES_PER_ITEM: 8192, MAX_ITEMS: 512};
  };
  const getMessage = (key, subs) => {
    if (key === '@@extension_id') return CFG.host;
    if (key === '@@ui_locale') return CFG.locale.replace('-', '_');
    if (key === '@@bidi_dir') return 'ltr';
    const m = CFG.messages[String(key).toLowerCase()];
    if (!m) return '';
    const list = subs == null ? [] : [].concat(subs).map(String);
    const numbered = s => s.replace(/\$\$|\$(\d)/g, (all, n) => n ? list[n - 1] ?? '' : '$');
    const holders = Object.fromEntries(Object.entries(m.placeholders || {}).map(([k, v]) => [k.toLowerCase(), v]));
    return m.message.split(/(\$[\w@]+\$)/).map(part => {
      const h = /^\$([\w@]+)\$$/.exec(part);
      return h && holders[h[1].toLowerCase()] ? numbered(holders[h[1].toLowerCase()].content || '') : numbered(part);
    }).join('');
  };
  const getURL = path => CFG.base + String(path || '').replace(/^\//, '');
  const enumOf = names => Object.fromEntries(names.split(' ').map(n => [n.toUpperCase().replace(/-/g, '_'), n]));

  const browser = {
    runtime: {
      id: CFG.id, getManifest: () => parse(stringify(manifest)), getURL, sendMessage, onMessage, onConnect,
      get lastError() { return lastError; },
      connect: (...a) => connect(undefined, a.find(x => x && typeof x === 'object')),
      openOptionsPage: api('runtime.openOptionsPage'),
      ...evs('runtime', 'onInstalled onStartup onSuspend onSuspendCanceled onUpdateAvailable onMessageExternal onConnectExternal'),
      OnInstalledReason: enumOf('install update'), PlatformOs: enumOf('linux mac win android'),
      ContextType: enumOf('TAB POPUP BACKGROUND')},
    storage: {local: area('local'), sync: area('sync'), managed: area('managed'), session: area('session'),
              onChanged: event('storage.onChanged')[0]},
    i18n: {getMessage, getUILanguage: () => CFG.locale, getAcceptLanguages: (...a) => settle(Promise.resolve([CFG.locale]), split(a)[1]),
           detectLanguage: (...a) => settle(Promise.resolve({isReliable: false, languages: []}), split(a)[1])},
    extension: {getURL, inIncognitoContext: false, isAllowedIncognitoAccess: (...a) => settle(Promise.resolve(false), split(a)[1]),
                isAllowedFileSchemeAccess: (...a) => settle(Promise.resolve(false), split(a)[1])}};

  if (page) {
    const may = new Set(CFG.permissions);
    Object.assign(browser.runtime, apis('runtime', 'getPlatformInfo getBrowserInfo reload setUninstallURL getContexts'), {
      requestUpdateCheck: (...a) => settle(Promise.resolve({status: 'no_update'}), split(a)[1]),
      getBackgroundPage: (...a) => settle(Promise.resolve(null), split(a)[1])});
    if (may.has('nativeMessaging')) Object.assign(browser.runtime, {
      sendNativeMessage: api('runtime.sendNativeMessage'),
      connectNative(name) {
        const pid = ctx + ':' + ++count, port = makePort(pid, String(name));
        call('runtime.connectNative', [pid, String(name)]);
        setTimeout(poll, 0);
        return port;
      }});
    // Other pages of the extension are out of reach here. An open popup is still
    // listed, by an empty stand-in, for extensions that ask whether there is one.
    const isPopup = location.hash === '#meridian-popup' || !!CFG.popup;
    Object.assign(browser.extension, {getBackgroundPage: () => null, getViews: ({type} = {}) =>
      [...(!type || (type === 'popup') === isPopup ? [globalThis] : []),
       ...(popupOpen && !isPopup && (!type || type === 'popup') ? [{closed: false, close() {}}] : [])]});

    const tabs = apis('tabs', 'query get getCurrent create update remove reload duplicate getZoom setZoom captureVisibleTab goBack goForward');
    const tabCall = (method, one) => (...a) => {     // (tabId?, details, cb?)
      const [args, cb] = split(a);
      if (typeof args[0] === 'object') args.unshift(null);
      const d = args[1] || {}, target = {tabId: args[0], allFrames: !!d.allFrames, frameIds: d.frameId == null ? undefined : [d.frameId]};
      const css = d.code != null ? {css: d.code} : {files: [d.file]};
      const how = method === 'executeScript' ? (d.code != null ? {code: d.code} : {files: [d.file]}) : css;
      return settle(call('scripting.' + method, [{target, ...how}]).then(r => r && r.map(x => x.result)), cb);
    };
    browser.tabs = {...tabs, TAB_ID_NONE: -1,
      sendMessage: (...a) => { const [args, cb] = split(a); return settle(call('send', [args[1], args[0], args[2]?.frameId ?? null]), cb); },
      connect: (id, info) => connect(id, info),
      executeScript: tabCall('executeScript'), insertCSS: tabCall('insertCSS'), removeCSS: tabCall('removeCSS'),
      detectLanguage: (...a) => settle(Promise.resolve('und'), split(a)[1]),
      ...evs('tabs', 'onCreated onUpdated onActivated onRemoved onMoved onReplaced onHighlighted onAttached onDetached onZoomChange')};
    browser.windows = {...apis('windows', 'get getCurrent getLastFocused getAll create update remove'),
      ...evs('windows', 'onCreated onRemoved onFocusChanged'), WINDOW_ID_NONE: -1, WINDOW_ID_CURRENT: -2};

    // Icons may arrive as raw pixels, which cannot be sent as they are.
    const drawn = img => {
      const c = document.createElement('canvas');
      c.width = img.width; c.height = img.height;
      c.getContext('2d').putImageData(img, 0, 0);
      return c.toDataURL();
    };
    const action = {...apis('action', 'getTitle setTitle getBadgeText setBadgeText getBadgeBackgroundColor setBadgeBackgroundColor setBadgeTextColor getPopup setPopup enable disable isEnabled openPopup getUserSettings'),
      setIcon: (...a) => {
        const [[d], cb] = split(a), pix = d.imageData;
        const biggest = pix && (pix.data ? pix : Object.values(pix).sort((x, y) => y.width - x.width)[0]);
        return settle(call('action.setIcon', [{tabId: d.tabId, path: d.path, data: biggest ? drawn(biggest) : undefined}]), cb);
      }, onClicked: event('action.onClicked')[0]};
    if (v3) browser.action = action;
    else if (manifest.page_action && !manifest.browser_action) browser.pageAction = {...action, show: action.enable, hide: action.disable};
    else browser.browserAction = action;

    browser.commands = {...apis('commands', 'getAll'), onCommand: event('commands.onCommand')[0]};
    browser.permissions = {...apis('permissions', 'contains getAll request remove'), ...evs('permissions', 'onAdded onRemoved')};
    browser.management = {...apis('management', 'getSelf uninstallSelf')};
    if (may.has('scripting')) {
      const run = api('scripting.executeScript');
      browser.scripting = {...apis('scripting', 'insertCSS removeCSS registerContentScripts unregisterContentScripts getRegisteredContentScripts updateContentScripts'),
        executeScript: (d, cb) => run({...d, func: d.func || d.function ? String(d.func || d.function) : undefined, function: undefined}, ...(cb ? [cb] : [])),
        ExecutionWorld: {ISOLATED: 'ISOLATED', MAIN: 'MAIN'}};
    }
    if (may.has('alarms'))
      browser.alarms = {...apis('alarms', 'create get getAll clear clearAll'), onAlarm: event('alarms.onAlarm')[0]};
    if (may.has('notifications'))
      browser.notifications = {...apis('notifications', 'create update clear getAll'), ...evs('notifications', 'onClicked onClosed onButtonClicked onShown')};
    if (may.has('webNavigation'))
      browser.webNavigation = {...apis('webNavigation', 'getFrame getAllFrames'),
        ...evs('webNavigation', 'onBeforeNavigate onCommitted onDOMContentLoaded onCompleted onErrorOccurred onHistoryStateUpdated onReferenceFragmentUpdated onCreatedNavigationTarget')};
    if (may.has('contextMenus') || may.has('menus')) {
      const clicks = {}, [clicked, ls] = event('contextMenus.onClicked');
      ls.add((info, tab) => clicks[info.menuItemId] && clicks[info.menuItemId](info, tab));
      const menu = {...apis('contextMenus', 'remove removeAll'), onClicked: clicked, ACTION_MENU_TOP_LEVEL_LIMIT: 6,
        ...evs('contextMenus', 'onShown onHidden'), refresh: () => Promise.resolve(),
        create: (d, cb) => {
          const id = d.id ?? 'item' + ++count;
          if (d.onclick) clicks[id] = d.onclick;
          settle(call('contextMenus.create', [{...d, id, onclick: undefined}]), cb || (() => 0));
          return id;
        },
        update: (id, d, cb) => { if (d.onclick) clicks[id] = d.onclick; return settle(call('contextMenus.update', [id, {...d, onclick: undefined}]), cb); },
        ContextType: enumOf('all page frame selection link editable image video audio action browser_action')};
      browser.contextMenus = browser.menus = menu;
    }
    if (may.has('idle')) browser.idle = {queryState: (...a) => settle(Promise.resolve('active'), split(a)[1]), setDetectionInterval() {}, ...evs('idle', 'onStateChanged')};
    if (may.has('history')) browser.history = {...apis('history', 'search'), ...evs('history', 'onVisited onVisitRemoved')};
    if (may.has('bookmarks')) browser.bookmarks = {...apis('bookmarks', 'getTree search create'), ...evs('bookmarks', 'onCreated onRemoved onChanged onMoved')};
    if (may.has('sessions')) browser.sessions = {...apis('sessions', 'restore getRecentlyClosed'), ...evs('sessions', 'onChanged')};
    if (may.has('search')) browser.search = apis('search', 'query search');
    if (may.has('downloads')) browser.downloads = {...apis('downloads', 'download'), ...evs('downloads', 'onCreated onChanged onErased')};
    if (may.has('declarativeNetRequest') || may.has('declarativeNetRequestWithHostAccess'))
      browser.declarativeNetRequest = {...apis('declarativeNetRequest',
          'getDynamicRules updateDynamicRules getSessionRules updateSessionRules getEnabledRulesets updateEnabledRulesets getAvailableStaticRuleCount isRegexSupported setExtensionActionOptions getMatchedRules'),
        MAX_NUMBER_OF_DYNAMIC_RULES: 30000, MAX_NUMBER_OF_SESSION_RULES: 5000, MAX_NUMBER_OF_REGEX_RULES: 1000,
        MAX_NUMBER_OF_ENABLED_STATIC_RULESETS: 50, MAX_NUMBER_OF_STATIC_RULESETS: 100, GUARANTEED_MINIMUM_STATIC_RULES: 30000,
        MAX_NUMBER_OF_UNSAFE_DYNAMIC_RULES: 5000, MAX_NUMBER_OF_UNSAFE_SESSION_RULES: 5000, DYNAMIC_RULESET_ID: '_dynamic', SESSION_RULESET_ID: '_session',
        RuleActionType: {BLOCK: 'block', REDIRECT: 'redirect', ALLOW: 'allow', UPGRADE_SCHEME: 'upgradeScheme', MODIFY_HEADERS: 'modifyHeaders', ALLOW_ALL_REQUESTS: 'allowAllRequests'},
        ResourceType: enumOf('main_frame sub_frame stylesheet script image font object xmlhttprequest ping csp_report media websocket webtransport webbundle other')};
    if (may.has('webRequest'))      // WebKit cannot offer this; the events exist but never happen
      browser.webRequest = {...evs('webRequest', 'onBeforeRequest onBeforeSendHeaders onSendHeaders onHeadersReceived onAuthRequired onResponseStarted onBeforeRedirect onCompleted onErrorOccurred'),
        handlerBehaviorChanged: (...a) => settle(Promise.resolve(), split(a)[1]), ResourceType: {}, OnBeforeRequestOptions: {}, OnBeforeSendHeadersOptions: {}, OnHeadersReceivedOptions: {}};

    if (!isPopup) return expose();
    // Popups are as big as their contents, up to Chrome's limits.
    let last = '';
    const measure = () => {
      const h = document.documentElement, b = document.body;
      if (!b) return;
      const old = h.style.width;
      h.style.width = 'max-content';
      const s = getComputedStyle(b), side = parseFloat(s.marginLeft) + parseFloat(s.marginRight);
      const w = Math.ceil(Math.max(b.getBoundingClientRect().width + side, 25));
      h.style.width = Math.min(w, 800) + 'px';
      const tall = Math.ceil(Math.max(b.getBoundingClientRect().height, b.scrollHeight > innerHeight ? b.scrollHeight : 0)
        + parseFloat(s.marginTop) + parseFloat(s.marginBottom));
      h.style.width = old;
      const now = Math.min(w, 800) + 'x' + Math.min(tall, 600);
      if (now !== last) { last = now; call('popup.size', now.split('x').map(Number)); }
    };
    addEventListener('load', () => {
      measure(); setTimeout(measure, 80); setTimeout(measure, 400);
      let timer = 0;
      new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(measure, 40); })
        .observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
    });
  }
  expose();
  function expose() { globalThis.browser = browser; globalThis.chrome = browser; }
})(__CFG__);
