"""Turns an extension's declarativeNetRequest rules into a WebKit content blocker."""
import re

LIMIT = 145_000            # WebKit refuses lists longer than 150,000 rules
TYPES = {"stylesheet": "style-sheet", "script": "script", "image": "image", "font": "font",
         "xmlhttprequest": "fetch", "ping": "ping", "media": "media", "websocket": "websocket",
         "object": "other", "other": "other", "csp_report": "other"}
HOST = r"^[^:]+://+([^:/]+\.)?"
SEP = r"[^a-zA-Z0-9_.%-]"


def quote(text):
    return re.sub(r"([.+?^${}()|\[\]\\/])", r"\\\1", text).replace(r"\/", "/")


def from_filter(f):
    """DNR's urlFilter: || domain anchor, | ends, * anything, ^ separator."""
    start = end = ""
    if f.startswith("||"):
        start, f = HOST, f[2:]
    elif f.startswith("|"):
        start, f = "^", f[1:]
    if f.endswith("|"):
        end, f = "$", f[:-1]
    elif f.endswith("^"):
        end, f = f"({SEP}.*)?$", f[:-1]
    f = f.strip("*") if not (start or end) else f
    body = "".join(".*" if c == "*" else SEP if c == "^" else quote(c) for c in f)
    return (start + body + end) or ".*"


def from_regex(r):
    """WebKit's filter regexes have no |, {n}, look-around or classes like \\w."""
    r = r.replace(r"\/", "/").replace(r"\d", "[0-9]").replace("(?:", "(")
    if re.search(r"\||[{}]|\(\?|\\[a-zA-Z0-9]|\[[^\]]*\[|[*+?]\?", r):
        return None
    return r


def usable(pattern):
    return pattern.isascii() and len(pattern) < 1500


def convert(rules):
    """Returns (WebKit rules, number that could not be expressed).

    Most rules cover everything but the page itself, which WebKit can only say
    with two rules each. Instead they cover the page too, a single rule then
    exempts all pages, and the few rules that are about pages follow it."""
    inner, pages, skipped = [], [], 0
    # Later rules win in WebKit; in DNR it is priority, and allow beats block.
    rank = {"block": 0, "upgradeScheme": 1, "allow": 2, "allowAllRequests": 3}
    rules = [r for r in rules if isinstance(r, dict)]
    rules.sort(key=lambda r: (r.get("priority", 1), rank.get(r.get("action", {}).get("type"), 0)))
    for r in rules:
        a, b = _rule(r.get("condition", {}), r.get("action", {}).get("type"))
        if not a and not b:
            skipped += 1
        inner += a
        pages += b
    if not inner and not pages:
        return [], skipped
    over = len(inner) + len(pages) + 1 - LIMIT
    if over > 0:            # drop the least important ones
        skipped += over
        inner = inner[over:]
    exempt = {"trigger": {"url-filter": ".*", "resource-type": ["document"], "load-context": ["top-frame"]},
              "action": {"type": "ignore-previous-rules"}}
    return [*inner, exempt, *pages], skipped


def _rule(c, kind):
    """(rules for what a page loads, rules for pages themselves)"""
    none = [], []
    action = {"block": "block", "allow": "ignore-previous-rules", "upgradeScheme": "make-https",
              "allowAllRequests": "ignore-previous-rules"}.get(kind)
    if not action or any(c.get(k) for k in ("requestMethods", "excludedRequestMethods", "tabIds",
                                            "excludedTabIds", "excludedRequestDomains",
                                            "responseHeaders", "excludedResponseHeaders")):
        return none
    if "regexFilter" in c:
        pattern = from_regex(c["regexFilter"])
    else:
        pattern = from_filter(c.get("urlFilter", ""))
    if not pattern:
        return none
    domains = c.get("requestDomains") or c.get("domains") and []
    if domains:
        if pattern.startswith("^"):
            return none
        tail = "" if pattern == ".*" else ".*" + pattern
        patterns = [HOST + quote(d) + "[:/]" + tail for d in domains]
    else:
        patterns = [pattern]
    patterns = [p for p in patterns if usable(p)]

    if kind == "allowAllRequests":
        # Everything on these pages, rather than requests to them.
        return [{"trigger": {"url-filter": ".*", "if-top-url": [p]}, "action": {"type": action}}
                for p in patterns], []
    base = {}
    if c.get("isUrlFilterCaseSensitive"):
        base["url-filter-is-case-sensitive"] = True
    if c.get("domainType") == "thirdParty":
        base["load-type"] = ["third-party"]
    elif c.get("domainType") == "firstParty":
        base["load-type"] = ["first-party"]
    inside, outside = c.get("initiatorDomains") or c.get("domains"), c.get("excludedInitiatorDomains")
    if inside:
        base["if-domain"] = ["*" + d.lower() for d in inside if d.isascii()]
        if not base["if-domain"]:
            return none
    elif outside:
        names = ["*" + d.lower() for d in outside if d.isascii()]
        if names:
            base["unless-domain"] = names

    wanted, unwanted = c.get("resourceTypes"), set(c.get("excludedResourceTypes") or ())
    # By default a rule covers everything except the page itself.
    every = {*TYPES, "sub_frame"}
    types = set(wanted) if wanted else every | ({"main_frame"} if unwanted else set())
    types -= unwanted

    def rules(**more):
        return [{"trigger": {"url-filter": p, **base, **more}, "action": {"type": action}} for p in patterns]
    kinds = sorted({TYPES.get(t, "document") for t in types if t in every})
    inner = rules() if types >= every else rules(**{"resource-type": kinds}) if kinds else []
    return inner, rules(**{"resource-type": ["document"], "load-context": ["top-frame"]}) if "main_frame" in types else []
