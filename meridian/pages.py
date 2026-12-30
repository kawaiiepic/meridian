"""HTML and JavaScript shown or run inside web views, plus blocking rules."""
import html
import json

BASE_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1d1d1f;--dim:#6e6e73;--link:#0066cc}
@media(prefers-color-scheme:dark){:root{--bg:#1c1c1e;--fg:#f5f5f7;--dim:#98989d;--link:#4da3ff}}
body{margin:0;background:var(--bg);color:var(--fg);font-family:"SF Pro Text","SF Pro",Inter,sans-serif}
a{color:var(--link)}
"""


def message(title, body, action=""):
    return f"""<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title><style>{BASE_CSS}
main{{max-width:520px;margin:24vh auto 0;padding:0 24px;text-align:center}}
h1{{font-size:26px;font-weight:600;letter-spacing:-.01em;margin:0 0 12px}}
p{{font-size:15px;line-height:1.5;color:var(--dim);margin:0 0 22px;overflow-wrap:anywhere}}
</style><main><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p>{action}</main>"""


def reader(article):
    by = f"<p class=by>{html.escape(article.get('byline') or '')}</p>"
    return f"""<!doctype html><meta charset=utf-8><title>{html.escape(article['title'])}</title><style>{BASE_CSS}
:root{{--bg:#fbfbf9}}@media(prefers-color-scheme:dark){{:root{{--bg:#1c1c1e;--fg:#e4e4e7}}}}
article{{font-optical-sizing:auto;max-width:680px;margin:0 auto;padding:56px 32px 96px;font:19px/1.62 "New York Small","New York",Georgia,serif;overflow-wrap:break-word}}
h1{{font-size:36px;line-height:1.15;margin:0 0 10px}}h2,h3{{line-height:1.25;margin:1.6em 0 .5em}}
.by{{font:14px "SF Pro Text","SF Pro",sans-serif;color:var(--dim);margin:0 0 32px}}
img,video{{max-width:100%;height:auto;border-radius:8px}}figure{{margin:1.6em 0}}
figcaption{{font-size:14px;color:var(--dim)}}pre{{overflow:auto;font-size:14px;padding:16px;background:#8882;border-radius:8px}}
code{{font-family:"SF Mono",monospace;font-size:.85em}}blockquote{{margin:1.4em 0;padding-left:20px;border-left:3px solid #8886;color:var(--dim)}}
table{{border-collapse:collapse;display:block;overflow:auto;font-size:15px}}td,th{{padding:6px 10px;border:1px solid #8884}}
</style><article><h1>{html.escape(article['title'])}</h1>{by}{article['html']}</article>"""


# Finds the element holding most of the paragraph text. With `full` false it
# only reports whether the page reads like an article.
READER_JS = r"""
(function(full){
  const junk='nav,aside,footer,form,button,input,select,script,style,noscript,iframe,object,embed,svg,link,meta,'+
    '[role=navigation],[role=complementary],[aria-hidden=true],[hidden],.sidebar,.comments,#comments,.share,.social,'+
    '.related,.newsletter,.advert,.ad,.mw-editsection,.navbox,.infobox,.reference,.noprint';
  const scores=new Map();
  for(const p of document.querySelectorAll('p')){
    if(p.closest('nav,aside,footer,form,.comments,#comments'))continue;
    const n=p.textContent.trim().length; if(n<60)continue;
    let e=p.parentElement;
    for(let k=1;e&&e!==document.documentElement&&k<=4;e=e.parentElement,k*=2)
      scores.set(e,(scores.get(e)||0)+n/k);
  }
  let best=null,top=0;
  for(const [e,s] of scores) if(s>top){top=s;best=e}
  if(!full) return String(top>1200);
  if(!best) return '';
  // Long sections can outscore the article around them: climb while the parent
  // still adds a good amount of paragraph text.
  const size=e=>[...e.querySelectorAll('p')].reduce((n,p)=>n+p.textContent.trim().length,0);
  for(let p=best.parentElement;p&&p!==document.body&&size(p)>size(best)*1.15;p=p.parentElement) best=p;
  const c=best.cloneNode(true);
  c.querySelectorAll(junk).forEach(e=>e.remove());
  c.querySelectorAll('h1').forEach(e=>e.remove());
  const keep=['href','src','srcset','alt','colspan','rowspan'];
  c.querySelectorAll('*').forEach(e=>{
    if(e.tagName==='IMG'&&!e.getAttribute('src')&&e.dataset.src)e.setAttribute('src',e.dataset.src);
    for(const a of [...e.attributes]) if(!keep.includes(a.name)) e.removeAttribute(a.name);
    const h=e.getAttribute('href'); if(h&&/^\s*javascript:/i.test(h)) e.removeAttribute('href');
  });
  const h1=document.querySelector('article h1,main h1,h1');
  const by=document.querySelector('meta[name=author]');
  return JSON.stringify({title:(h1&&h1.textContent.trim())||document.title,
    byline:[by&&by.content,location.hostname.replace(/^www\./,'')].filter(Boolean).join(' · '),
    html:c.innerHTML});
})(%s)
"""

TRACKERS = """google-analytics.com googletagmanager.com googlesyndication.com googleadservices.com
doubleclick.net adservice.google.com connect.facebook.net scorecardresearch.com quantserve.com
hotjar.com mixpanel.com segment.io segment.com amplitude.com fullstory.com mouseflow.com
crazyegg.com chartbeat.com newrelic.com nr-data.net optimizely.com criteo.com criteo.net
taboola.com outbrain.com adnxs.com rubiconproject.com pubmatic.com openx.net casalemedia.com
amazon-adsystem.com adsrvr.org moatads.com bluekai.com krxd.net demdex.net everesttech.net
branch.io appsflyer.com adjust.com clarity.ms bat.bing.com ads-twitter.com analytics.tiktok.com
ads.linkedin.com px.ads.linkedin.com snap.licdn.com sc-static.net yandex.ru/metrika
adform.net smartadserver.com teads.tv sharethrough.com bidswitch.net id5-sync.com
rlcdn.com agkn.com mathtag.com media.net zedo.com adroll.com""".split()


def block_rules():
    """The trackers above, as a WebKit content blocker, third-party only."""
    rules = []
    for t in TRACKERS:
        pattern = r"^https?://([^/]+\.)?" + t.replace(".", r"\.") + "[:/]"
        rules.append({"trigger": {"url-filter": pattern, "load-type": ["third-party"]},
                      "action": {"type": "block"}})
    return json.dumps(rules).encode()
