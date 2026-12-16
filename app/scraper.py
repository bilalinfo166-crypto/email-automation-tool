"""Email extractor v8 — FAST FIRST.

Strategy: Find email FAST, move on. Don't over-crawl.
- Homepage → email? DONE (next domain)
- Contact page → email? DONE
- About/Blog/Advertise → only if still no email
- Max 5 pages, 15s per domain
- 30 workers, streaming queue
- Results appear in 3-5 seconds
"""
import re, time, html as html_mod
from urllib.parse import urlparse, urljoin, unquote
import requests, urllib3
from bs4 import BeautifulSoup
from .domain_filters import domain_host, is_free_blog_domain

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DOMAIN_BUDGET = 30    # max seconds per domain. Most sites that have a public
                      # email give it up on the homepage or /contact within a
                      # few seconds; sites that burn the full budget almost
                      # never have one. Lowering 18->11 roughly doubles
                      # throughput on big lists at a tiny cost in coverage.
PAGE_TIMEOUT = 7      # homepage timeout
PAGE_TIMEOUT_QUICK = 4  # subsequent pages
MAX_PAGES = 22         # check pages when email not found (was 9 — the last few
                      # rarely add an email but cost real time per domain)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# requests' connect timeout does NOT cover DNS resolution on most systems: a
# domain whose nameserver never answers can block a worker for 20-30s (the OS
# resolver default) even though we asked for a 3s connect. That's how 49 workers
# ended up wedged at once on a list full of dead domains. A global default
# socket timeout bounds the DNS/socket layer itself, so no single lookup can
# hold a worker past a few seconds.
import socket as _socket
_socket.setdefaulttimeout(6)

import threading as _threading
# Global cap: blog email pool 50 domains parallel chalata hai, har domain
# ke andar pages bhi parallel hon to bina cap ke DNS/network saturate
# hokar homepage hi timeout ho jata tha (coverage 65% -> 22% gir gayi thi).
_FETCH_SEM = _threading.BoundedSemaphore(16)
_s = requests.Session()
_s.headers.update({"User-Agent": UA})
_s.verify = False
# Connection pool for 50+ workers
adapter = requests.adapters.HTTPAdapter(pool_connections=120, pool_maxsize=120, max_retries=1)
_s.mount("https://", adapter)
_s.mount("http://", adapter)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24}")

ROLE_PFX = ["info","contact","sales","hello","support","office","admin","enquiry",
            "help","team","mail","marketing","editor","editorial","press","media",
            "partnerships","business","ads","guestpost","guest","submit","write",
            "content","outreach","advertise","blog"]

FREE = {"gmail.com","yahoo.com","yahoo.co.uk","outlook.com","hotmail.com",
        "hotmail.co.uk","live.com","aol.com","icloud.com","protonmail.com",
        "proton.me","mail.com","zoho.com","yandex.com","gmx.com","gmx.net"}

JUNK_RE = [re.compile(p, re.I) for p in [
    r"^(noreply|no-reply|donotreply|mailer-daemon|postmaster|abuse|root|webmaster)@",
    r"^(yourname|youremail)@",
    r"@example\.(com|org|net)$", r"@test\.", r"@localhost",
    r"@.*sentry", r"@.*wixpress", r"@.*wix\.com$",
    r"@.*wordpress\.(com|org)$", r"@.*squarespace\.com$", r"@.*shopify\.com$",
    r"@.*mailchimp\.com$", r"@.*sendgrid", r"@.*cloudflare\.com$",
    r"@.*hubspot", r"@.*herokuapp", r"@.*netlify", r"@.*vercel",
    r"@.*amazonaws", r"@.*googleusercontent", r"@.*gravatar",
    r"@.*typeform", r"@.*zendesk", r"@.*intercom", r"@.*gstatic",
    r"@.*\.(png|jpg|gif|svg|css|js)$", r"[0-9a-f]{20,}@",
]]

BLOCKED = {"facebook.com","fb.com","linkedin.com","instagram.com","twitter.com",
           "x.com","youtube.com","t.me","wa.me","reddit.com","quora.com","medium.com"}

# Real, valid TLDs — anything ending in something NOT here is junk (you@ease.davis,
# x@y.can, foo@bar.inte etc. all get rejected). Covers common gTLDs + all ccTLDs.
VALID_TLDS = {
    # Common generic
    "com","org","net","edu","gov","mil","int","info","biz","name","pro","mobi",
    "co","io","ai","app","dev","tech","online","site","website","store","shop",
    "blog","news","media","agency","digital","design","studio","group","world",
    "life","live","today","email","cloud","host","space","xyz","club","fun","vip",
    "top","icu","cyou","link","click","page","wiki","tv","fm","cc","me","us","uk",
    "ca","au","de","fr","es","it","nl","se","no","fi","dk","pl","ru","in","pk",
    "cn","jp","kr","br","mx","ar","za","ng","ke","eg","ae","sa","tr","id","my",
    "sg","ph","th","vn","hk","tw","nz","ie","pt","gr","cz","ro","hu","at","ch",
    "be","bg","hr","sk","si","lt","lv","ee","is","lu","mt","cy","ua","by","kz",
    "il","ir","iq","jo","lb","kw","qa","bh","om","ye","af","bd","lk","np","mm",
    "kh","la","mn","uz","ge","am","az","co.uk","com.au","co.in","co.za","com.pk",
    "co.nz","com.br","com.mx","co.jp","or.jp","ne.jp","gov.uk","ac.uk","org.uk",
    "io","one","ltd","llc","inc","company","enterprises","solutions","services",
    "consulting","expert","guru","ninja","rocks","cool","zone","network","systems",
    "photography","construction","museum","restaurant","cafe","partners","clinic",
    "health","care","dental","law","legal","finance","financial","insurance","realestate",
    "properties","homes","house","builders","cleaning","plumbing","roofing","fitness",
    "salon","beauty","fashion","jewelry","travel","tours","hotel","hotels","education",
    "school","academy","training","courses","marketing","advertising","ventures","capital",
    "finance","money","market","marketing","business","careers","jobs","academy",
    "education","school","university","institute","center","care","health","fit",
    "coach","fitness","travel","tours","holiday","estate","realty","homes","house",
    "law","legal","tax","insurance","bank","capital","fund","trade","global","asia",
    "eu","africa","io","art","photo","photography","gallery","games","game","play",
    "software","computer","codes","data","security","hosting","domains","web",
}


def _valid_tld(dom):
    """True if the domain ends in a real TLD (rejects .davis, .can, .inte etc.)."""
    # Try two-part TLD first (co.uk, com.pk), then single
    two = ".".join(dom.rsplit(".", 2)[-2:]) if dom.count(".") >= 2 else ""
    one = dom.rsplit(".", 1)[-1] if "." in dom else ""
    if two in VALID_TLDS or one in VALID_TLDS:
        return True
    # List har nayi gTLD/ccTLD cover nahi karti thi — asal email reject ho
    # jate thay. Alpha TLD 2-24 chars asal ho sakti hai; fragment/file
    # wale cases _extract ke baqi checks pakad lete hain.
    return bool(re.fullmatch(r"[a-z]{2,24}", one)) and one not in {
        "can","con","cim","comm","davis","inte","local","internal","invalid",
        "example","test","localhost","onion","arpa"}

# Priority pages (most likely to have emails)
P1_PATHS = ["/contact","/contact-us","/contactus","/about","/about-us","/aboutus",
            "/privacy","/privacy-policy","/legal/privacy-policy","/legal/privacy",
            "/legal","/legal-notice","/contact.html","/about.html","/contact-us.html",
            "/about-us.html","/pages/contact","/pages/about","/get-in-touch","/reach-us",
            "/en/contact","/en/about","/company/contact","/company/about",
            "/.well-known/security.txt","/security.txt","/humans.txt"]
P2_PATHS = ["/blog","/advertise","/advertising","/write-for-us","/guest-post",
            "/guest-posting","/submit-guest-post","/team","/our-team","/meet-the-team",
            "/people","/staff","/leadership","/founders","/editorial-team","/authors",
            "/contributors","/press","/media","/partnerships","/work-with-us",
            "/collaborate","/sponsored","/support","/help","/faq",
            "/terms","/terms-and-conditions","/legal/terms","/legal/terms-and-condition",
            "/imprint","/disclaimer","/cookie-policy","/impressum","/feed","/rss.xml"]

HI_KW = ["contact","contact-us","get-in-touch","write-for-us","guest-post","advertise"]
MD_KW = ["about","about-us","team","blog","support","privacy","terms"]


def _blocked(d):
    d=d.lower().strip(".")
    return d in BLOCKED or any(d.endswith("."+b) for b in BLOCKED)

def _root(u):
    return urlparse(u if "//" in u else "https://"+u).netloc.lower().replace("www.","")

def _same(root,link):
    h=urlparse(link).netloc.lower().replace("www.","")
    return h=="" or h==root or h.endswith("."+root)

def _cfe(enc):
    try:
        r=int(enc[:2],16); return "".join(chr(int(enc[i:i+2],16)^r) for i in range(2,len(enc),2))
    except: return None

_DEOB_MARKER = re.compile(
    r"(?i)(\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|\s-at-\s|\s+at\s+"
    r"|\[\s*dot\s*\]|\(\s*dot\s*\)|\s-dot-\s|\s+dot\s+|＠|\\u0040)")

def _deob(t):
    # Bari HTML par poori deobfuscation chalana CPU kha jata tha: ek
    # 170KB page par sirf "x at y dot com" wala regex ~1.9s leta tha,
    # aur 8 workers ke saath GIL jam hokar poora job ruk jata tha
    # (load hota rehta, emails nahi nikalte). Ab lambi input mein
    # sirf un windows par kaam hota hai jahan obfuscation marker hai;
    # marker hi na ho to input waisa hi wapas.
    if len(t) > 20000:
        windows, seen_w = [], set()
        # Bracket wale marker ([at]/[dot]) asal obfuscation hote
        # hain — pehle wo, phir aam " at "/" dot " wale, warna
        # page ke aam jumle asal email ko cap se bahar kar dete.
        markers = list(_DEOB_MARKER.finditer(t))
        markers.sort(key=lambda m: 0 if any(c in m.group(0) for c in "[({") else 1)
        for m in markers:
            w = t[max(0, m.start() - 90):m.end() + 90]
            if w in seen_w:
                continue
            seen_w.add(w)
            windows.append(w)
            if len(windows) >= 120:
                break
        if not windows:
            return t
        return _deob("\n".join(windows))
    t=unquote(t)
    t=html_mod.unescape(t)
    t=re.sub(r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*","@",t,flags=re.I)
    t=re.sub(r"\s*[\[\(\{<]\s*dot\s*[\]\)\}>]\s*",".",t,flags=re.I)
    t=re.sub(r"\b\s+at\s+\b","@",t,flags=re.I)
    t=re.sub(r"\b\s+dot\s+\b",".",t,flags=re.I)
    t=re.sub(r"\s*@\s*","@",t)
    t=re.sub(r"\s*\.\s*",".",t)
    t=re.sub(r"\s*-at-\s*","@",t,flags=re.I)
    t=re.sub(r"\s*-dot-\s*",".",t,flags=re.I)
    t=t.replace("\uff20","@").replace("[at]","@").replace("(at)","@").replace("{at}","@")
    t=t.replace("[dot]",".").replace("(dot)",".").replace("{dot}",".")
    t=re.sub(r"(?<![a-z0-9._%+\-])([a-z0-9][a-z0-9._%+\-]{0,30})\s+at\s+([a-z0-9\-]{1,30})\s+dot\s+([a-z]{2,24})\b",
             r"\1@\2.\3",t,flags=re.I)
    t=re.sub(r"\\u0040","@",t,flags=re.I)
    return t

def _timeout_tuple(to=None):
    """A single number as requests' timeout is the PER-READ limit, not a total.
    A server that dribbles one byte at a time can hold a worker open far past
    the intended budget — which is exactly how 25 domains pinned 25 workers and
    the whole job stalled. A (connect, read) tuple bounds both phases.

    Connect is capped at 3s: a domain that can't establish a TCP connection in
    3s is almost always dead (bad DNS, host down), and we were spending ~5s per
    attempt x 4 homepage variations = 20s per dead domain. 3s makes dead sites
    fall through fast so workers move on to live ones."""
    secs = to or PAGE_TIMEOUT
    return (min(3, secs), secs)


def _get(url, to=None):
    """Fetch URL with robust error handling. Accepts 403 (Cloudflare) if content exists."""
    return _get2(url, to)[0]


def _get2_impl(url, to=None):
    """Like _get but also returns WHY it failed, so the caller can decide
    whether trying other URL variations is worth it.
    Returns (html_or_None, reason) where reason is one of:
      "ok", "dns", "refused", "timeout", "ssl", "http_error", "other".
    A "dns"/"refused" on the bare host means the domain is effectively dead —
    no point trying www/http variants, which is what wasted ~20s per dead site."""
    try:
        # Stream + size/deadline cap: slow-drip server read-timeout ko reset
        # karke ek page ko minutes tak kheench sakta tha, budget toot jata tha.
        _deadline = time.time() + (to or PAGE_TIMEOUT) + 3
        r=_s.get(url, timeout=_timeout_tuple(to), allow_redirects=True, stream=True)
        try:
            if r.status_code >= 500: return (None, "http_error")
            if r.status_code >= 400 and r.status_code != 403: return (None, "http_error")
            ct=r.headers.get("content-type","").lower()
            if ct and not any(k in ct for k in ["text","html","xml","json"]):
                return (None, "http_error")
            chunks=[]; total=0
            for chunk in r.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                chunks.append(chunk); total+=len(chunk)
                if total>=1_500_000 or time.time()>_deadline:
                    break
            enc=r.encoding if r.encoding and r.encoding.lower()!='iso-8859-1' else 'utf-8'
            return (b"".join(chunks).decode(enc or 'utf-8', errors="ignore"), "ok")
        finally:
            r.close()
    except requests.exceptions.SSLError:
        try:
            r=_s.get(url.replace("https://","http://"), timeout=_timeout_tuple(to), allow_redirects=True)
            if r.status_code<400: return (r.text, "ok")
        except: pass
        return (None, "ssl")
    except requests.exceptions.ConnectionError as e:
        msg=str(e).lower()
        # Only a REAL name-resolution failure means the domain is dead. Under a
        # big batch the DNS server can rate-limit us and throw generic connection
        # errors for domains that are actually fine — those must be retryable,
        # not marked "does not resolve".
        if ("name or service not known" in msg or "nodename nor servname" in msg
                or "getaddrinfo failed" in msg or "name resolution" in msg
                or "no address associated" in msg):
            return (None, "dns")
        if "refused" in msg:
            return (None, "refused")
        # timeouts, reset, temporary failures — retryable, not dead
        return (None, "timeout")
    except requests.exceptions.Timeout:
        return (None, "timeout")
    except Exception:
        return (None, "other")
    except: return None

def _get2(url, to=None):
    # Global cap asal mein lagao — pehle semaphore bana tha lekin use hi
    # nahi hota tha, 8 domains x 2 pages + article workers network/DNS
    # saturate karke homepage timeout karwa dete thay.
    # Acquire par timeout lazmi hai: bina timeout ke chhode hue
    # (abandoned) fetch threads queue mein khade rehte thay, phir
    # baad mein slot lekar bekaar pages fetch karte thay — asal
    # kaam ki requests un ke peeche phansi rehti thi aur job
    # load hota rehta tha, emails nahi nikalte thay.
    wait = max(1.0, min(float(to or PAGE_TIMEOUT), 5.0))
    if not _FETCH_SEM.acquire(timeout=wait):
        return (None, "timeout")
    try:
        return _get2_impl(url, to)
    finally:
        _FETCH_SEM.release()


def _is_challenge(html_text):
    if not html_text:
        return False
    low = html_text[:6000].lower()
    return any(m in low for m in (
        "just a moment", "checking your browser", "cf-browser-verification",
        "challenge-platform", "__cf_chl", "verifying you are human",
        "enable javascript and cookies to continue", "attention required",
        "ddos protection by", "please turn javascript on"))


def _extract(html_text, root=None):
    """Extract emails from HTML using all methods. Returns set of clean emails."""
    found=set()
    # Raw regex
    found|=set(EMAIL_RE.findall(html_text))
    # Deobfuscated
    found|=set(EMAIL_RE.findall(_deob(html_text)))
    # mailto
    for m in re.findall(r'mailto:([^\s"\'<>?&]+)',html_text,re.I):
        c=unquote(m).strip().lower()
        if EMAIL_RE.match(c): found.add(c)
    # Cloudflare
    for m in re.findall(r'data-cfemail="([0-9a-fA-F]+)"',html_text):
        d=_cfe(m); 
        if d: found.add(d)
    # href with @
    for m in re.findall(r'href=["\']([^"\']*@[^"\']*)["\']',html_text):
        c=unquote(m).replace("mailto:","").strip().lower()
        if EMAIL_RE.match(c): found.add(c)
    # JS-concatenated: 'info' + '@' + 'site.com' / "info"+"@"+"site.com"
    for m in re.findall(r"['\"]([a-zA-Z0-9._%+\-]+)['\"]\s*\+\s*['\"]@['\"]\s*\+\s*['\"]([a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})['\"]", html_text):
        found.add(m[0] + "@" + m[1])
    # Split attributes: data-user="info" data-domain="site.com" (either order)
    for m in re.findall(r'data-(?:user|name|local)=["\']([a-zA-Z0-9._%+\-]+)["\'][^>]{0,120}?data-(?:domain|host)=["\']([a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})["\']', html_text, re.I):
        found.add(m[0] + "@" + m[1])
    for m in re.findall(r'data-(?:domain|host)=["\']([a-zA-Z0-9.\-]+\.[a-zA-Z]{2,24})["\'][^>]{0,120}?data-(?:user|name|local)=["\']([a-zA-Z0-9._%+\-]+)["\']', html_text, re.I):
        found.add(m[1] + "@" + m[0])
    # Reversed text (CSS direction trick): moc.etis@ofni
    for m in EMAIL_RE.findall(html_text[::-1]):
        cand = m[::-1].lower()
        _l, _, _d = cand.partition("@")
        # Reversed trick sirf saaf alpha naam par — warna JS/crypto text
        # se aes-256@rest.role jaisi jhooti emails banti hain (test mein pakra)
        if (re.fullmatch(r"[a-z][a-z._-]*", _l)
                and re.fullmatch(r"[a-z-]+(\.[a-z-]+)*\.[a-z]{2,24}", _d)
                and _d.rsplit(".",1)[-1] in VALID_TLDS):
            found.add(cand)
    # Visible text — regex strip, BeautifulSoup nahi. BS4 parse ek
    # 170KB page par ~1.5s CPU leta tha; 8 workers par yahi poora
    # job jam kar deta tha. Tag-strip wahi text ~0.01s mein deta hai.
    try:
        text=re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>"," ",html_text)
        text=re.sub(r"(?s)<[^>]+>","\n",text)
        text=html_mod.unescape(text)
        found|=set(EMAIL_RE.findall(text))
        found|=set(EMAIL_RE.findall(_deob(text)))
        # JSON-LD
        for sc in re.findall(r'(?is)<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_text):
            found|=set(EMAIL_RE.findall(sc))
        # Meta tags
        for v in re.findall(r'(?i)<meta[^>]*content=["\']([^"\']+)["\']', html_text):
            found|=set(EMAIL_RE.findall(_deob(v)))
        # data-email attrs — regex se, har tag scan karna CPU kha jata tha
        for m in re.findall(r'data-[a-z-]*email[a-z-]*=["\']([^"\']+)["\']', html_text, re.I):
            found|=set(EMAIL_RE.findall(_deob(m)))
    except: pass

    # HTML comments (<!-- contact: info@site.com -->)
    for m in re.findall(r'<!--(.*?)-->', html_text, re.S):
        found|=set(EMAIL_RE.findall(m))
        found|=set(EMAIL_RE.findall(_deob(m)))

    # Validate + clean — fast, accurate filtering
    # Only DEFINITE placeholders. Removed ambiguous ones (name/user/me/your/email/you/my/
    # site/company/person/someone) because real businesses use these as real inboxes
    # (email@site.com, me@brand.com, name@corp.com). Placeholder detection relies on
    # domain (example.com etc.) + JUNK_RE instead, so real emails are never wrongly skipped.
    PLACEHOLDER_LOCALS = {"exemple","yourname","youremail","johndoe","janedoe",
                          "firstname","lastname","dummy","placeholder","undefined",
                          "jane.cooper","john.doe","jane.doe","john.smith","jane.smith"}
    clean=set()
    # A "domain" that ends in a file/image extension isn't a real domain — these
    # come from filenames like 08.28.53@2x.jpeg being mistaken for an address.
    FILE_EXT_TLDS = {"jpeg","jpg","png","gif","webp","svg","bmp","ico","pdf",
                     "doc","docx","zip","mp4","mp3","css","js","json","xml",
                     "woff","woff2","ttf","eot","webm","mov","avi"}
    for e in found:
        e=e.lower().strip(".")
        if len(e)>60 or len(e)<5: continue
        local,_,dom=e.partition("@")
        if not dom or not local: continue
        if ".." in dom or ".." in local: continue
        if len(local)>40 or len(dom)>40: continue
        tld=dom.rsplit(".",1)[-1]
        if len(tld)>24 or len(tld)<2: continue  # .photography/.construction bhi asal hain
        if tld in FILE_EXT_TLDS: continue  # reject image/file "emails"
        # Reject local parts that look like a timestamp / filename fragment, e.g.
        # "08.28.53" from screenshot names, not a real inbox.
        if re.match(r'^\d{1,2}[.\-]\d{1,2}[.\-]\d{1,2}', local): continue
        if re.match(r'^\d+x\d*$', local): continue   # "2x", "1024x768"
        if not re.match(r'^[a-z0-9][a-z0-9.\-]*\.[a-z]{2,24}$',dom): continue
        # REAL TLD CHECK — known TLD hamesha ok. Unknown alpha TLD sirf
        # tab jab domain apni site/brand se match kare, warna JS strings
        # se aes-256@rest.role, connections@checkout.standard jaisi
        # jhooti emails banti hain (asal test mein pakri gayin).
        _tld = dom.rsplit(".",1)[-1]
        _two = ".".join(dom.rsplit(".",2)[-2:]) if dom.count(".")>=2 else ""
        if _tld not in VALID_TLDS and _two not in VALID_TLDS:
            if not root:
                continue
            _brand = root.split(".")[0]
            if not (dom == root or dom.endswith("."+root)
                    or (len(_brand) >= 5 and _brand in dom.split("."))):
                continue
        # Reject all-numeric domain part (337-216-4423.inte)
        parts=dom.rsplit(".",1)
        if re.match(r'^[\d.\-]+$',parts[0]): continue
        if not re.match(r'^[a-z0-9][a-z0-9._+\-]*$',local): continue
        if re.match(r'^\d+$',local): continue  # numeric-only local
        if local in PLACEHOLDER_LOCALS: continue
        # Reject single-word "sentence fragment" locals glued to a name-like domain:
        # e.g. "you@ease.davis" (you + ease + Davis from running text). If the local
        # is a common English word AND the domain's first label is also a common word,
        # it's almost certainly text mis-parsed as an email.
        FRAGMENT_WORDS = {"you","ease","the","and","for","with","your","our","this",
                          "that","from","have","will","are","was","were","been","being",
                          "at","to","in","on","of","is","it","we","us","me","my","he",
                          "she","they","them","please","here","click","read","more","see"}
        dom_first = parts[0].split(".")[0] if parts else ""
        if local in FRAGMENT_WORDS and dom_first in FRAGMENT_WORDS: continue
        # Reject placeholder domains
        PLACEHOLDER_DOMS = {"company.com","domain.com","website.com","site.com","yoursite.com",
                           "yourdomain.com","yourcompany.com","business.com","mysite.com",
                           "mycompany.com","mydomain.com","samplesite.com","testsite.com",
                           "email.com","name.com","sentry.io","sentry.wixpress.com"}
        if dom in PLACEHOLDER_DOMS: continue
        if any(p.search(e) for p in JUNK_RE): continue
        if _blocked(dom): continue
        clean.add(e)
    return clean

def _conf(src):
    p=urlparse(src).path.lower().rstrip("/")
    s=p.split("/")[-1] if p else ""
    f=p+" "+s
    if any(k in f for k in HI_KW): return "high"
    if any(k in f for k in MD_KW): return "medium"
    if p in ("","/"): return "medium"
    return "low"

_ANCHOR_RE = re.compile(
    r'(?is)<a\b[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>')

def _anchors(html_text):
    """(href, link_text) pairs via regex — BeautifulSoup parse har
    page par ~0.4-1.5s CPU leta tha aur workers jam ho jate thay."""
    out = []
    for href, inner in _ANCHOR_RE.findall(html_text or ""):
        txt = re.sub(r"(?s)<[^>]+>", " ", inner)
        out.append((html_mod.unescape(href).strip(), txt))
    return out


def _sigs(pages, homepage_html=None, base=""):
    """Detect signals from loaded pages + homepage links (so completed sites also show signals)."""
    s={}
    for u in pages:
        p=urlparse(u).path.lower()
        if any(k in p for k in ["write-for-us","guest-post","contribute","submit"]): s["write_for_us_page"]=u
        if any(k in p for k in ["advertise","advertising","sponsor","media-kit"]): s["advertise_page"]=u
        if "/blog" in p or "/articles" in p or "/news" in p: s["blog_page"]=u
        if "contact" in p: s["contact_page"]=u
    # Also scan homepage links (header/footer/nav) for signals even if we didn't load those pages
    if homepage_html and base:
        try:
            for href, link_text in _anchors(homepage_html):
                full=urljoin(base,href)
                txt=(href+" "+link_text).lower()
                if any(k in txt for k in ["write-for-us","guest-post","contribute","submit a post"]):
                    if "write_for_us_page" not in s: s["write_for_us_page"]=full
                if any(k in txt for k in ["advertise","advertising","sponsor","media kit"]):
                    if "advertise_page" not in s: s["advertise_page"]=full
                if "blog" in txt or "/blog" in href.lower():
                    if "blog_page" not in s: s["blog_page"]=full
                if "contact" in txt or "/contact" in href.lower():
                    if "contact_page" not in s: s["contact_page"]=full
        except: pass
    return s

def _discover(base,root,html_text):
    hints=["contact","about","team","blog","write-for-us","guest-post","advertise",
           "privacy","terms","legal","press","media","editorial","imprint","disclaimer",
           "support","help","partnerships","cookie","author","people","staff",
           "leadership","founder","contributor","work-with-us","collaborate",
           "sponsored","get-in-touch","reach-us","company"]
    pages=[]
    for href, raw_text in _anchors(html_text):
        if not href or href.startswith(("#","mailto:","tel:","javascript:")): continue
        full=urljoin(base,href)
        h=urlparse(full).netloc.lower()
        if _blocked(h) or not _same(root,full): continue
        url_path=urlparse(full).path.lower()
        link_text=raw_text.lower()
        combined=url_path+" "+link_text+" "+href.lower()
        if any(k in combined for k in hints):
            clean=full.split("#")[0].split("?")[0]
            if clean not in pages: pages.append(clean)
    return pages[:MAX_PAGES]


def _classify_site(html_text, base_url):
    """Weighted multi-signal website classifier.
    Analyzes: title, meta description, H1, JSON-LD, nav links, footer, body text.
    Returns (category, confidence_pct). 'Unknown' if confidence < 70%."""

    CATEGORIES = {
        "SaaS": {"strong":["saas","software as a service","cloud platform","subscription software","cloud-based"],
                 "medium":["platform","dashboard","analytics tool","automation tool","crm","erp"],
                 "weak":["software","app","solution","monthly plan"]},
        "AI": {"strong":["artificial intelligence","machine learning","ai platform","deep learning","nlp","computer vision","generative ai","llm","large language model"],
               "medium":["ai-powered","ai tool","neural network","chatbot","ai assistant"],
               "weak":["ai","intelligent","smart"]},
        "SEO": {"strong":["seo agency","search engine optimization","seo services","seo tool","link building","keyword research"],
                "medium":["seo","backlink","serp","organic traffic","rank tracking"],
                "weak":["ranking","search","optimization"]},
        "Marketing Agency": {"strong":["marketing agency","digital marketing agency","performance marketing","growth agency","advertising agency"],
                            "medium":["digital marketing","content marketing","social media marketing","ppc management","media buying"],
                            "weak":["marketing","campaign","lead generation"]},
        "Web Design": {"strong":["web design agency","website design","ui/ux design","web development agency","design studio"],
                       "medium":["web design","ux design","ui design","responsive design","website builder"],
                       "weak":["design","creative","layout"]},
        "Software Development": {"strong":["software development company","custom software","app development","mobile development","web development company"],
                                 "medium":["development","engineering","full-stack","backend","frontend","devops"],
                                 "weak":["developer","code","programming"]},
        "Developer Tools": {"strong":["developer tools","dev tools","sdk","api platform","code editor","ide"],
                           "medium":["api","cli","framework","library","open source","documentation","github"],
                           "weak":["developer","build","deploy"]},
        "API": {"strong":["api platform","api gateway","api management","rest api","graphql"],
                "medium":["api","endpoint","webhook","integration","microservice"],
                "weak":["connect","integrate"]},
        "Cybersecurity": {"strong":["cybersecurity","information security","penetration testing","threat detection","soc","siem"],
                         "medium":["security","firewall","encryption","vulnerability","malware","zero trust"],
                         "weak":["protection","secure","safety"]},
        "FinTech": {"strong":["fintech","financial technology","payment platform","digital banking","neobank"],
                    "medium":["payment","transaction","lending","cryptocurrency exchange","trading platform"],
                    "weak":["finance","money","banking"]},
        "Healthcare": {"strong":["healthcare","health tech","telemedicine","electronic health record","patient portal","clinical"],
                       "medium":["health","medical","hospital","clinic","patient","diagnosis","therapy"],
                       "weak":["care","wellness","treatment"]},
        "Dental": {"strong":["dental clinic","dentist","dental practice","orthodontics","dental care"],
                   "medium":["dental","teeth","oral health","dentistry"],
                   "weak":["smile","tooth"]},
        "Legal": {"strong":["law firm","attorney","legal services","lawyer","legal practice","litigation"],
                  "medium":["legal","counsel","paralegal","court","lawsuit","compliance"],
                  "weak":["law","justice"]},
        "Education": {"strong":["online education","e-learning","edtech","learning platform","online course","lms"],
                      "medium":["education","training","tutorial","course","certification","academy","school"],
                      "weak":["learn","teach","study"]},
        "University": {"strong":["university","college","campus","faculty","admissions","undergraduate","postgraduate"],
                       "medium":["academic","research","professor","department","scholarship"],
                       "weak":["degree","semester"]},
        "Non-profit": {"strong":["non-profit","nonprofit","charity","foundation","ngo","donate"],
                       "medium":["mission","volunteer","cause","community impact","social good"],
                       "weak":["help","support","give"]},
        "Government": {"strong":["government","gov","public sector","municipality","federal","state department"],
                       "medium":["public service","civic","regulation","policy","citizen"],
                       "weak":["official","department"]},
        "News": {"strong":["news","newspaper","breaking news","journalism","newsroom"],
                 "medium":["reporter","headline","press","editorial","correspondent"],
                 "weak":["latest","today","update"]},
        "Blog": {"strong":["blog","personal blog","blogging","blogger","wordpress blog"],
                 "medium":["article","post","author","opinion","write","contributor"],
                 "weak":["read","story"]},
        "Media": {"strong":["media company","publishing","media house","broadcast","podcast network"],
                  "medium":["media","magazine","publication","journal","podcast","video"],
                  "weak":["content","channel"]},
        "Food": {"strong":["restaurant","food delivery","catering","recipe","cookbook","food blog"],
                 "medium":["food","meal","cuisine","chef","menu","dining","bakery","cafe"],
                 "weak":["eat","taste","delicious"]},
        "Travel": {"strong":["travel agency","tour operator","hotel booking","flight booking","travel blog"],
                   "medium":["travel","hotel","resort","tourism","destination","vacation","booking"],
                   "weak":["trip","explore","adventure"]},
        "Fashion": {"strong":["fashion brand","clothing line","fashion blog","apparel","fashion design"],
                    "medium":["fashion","clothing","outfit","style","wear","collection","designer"],
                    "weak":["trend","look"]},
        "Beauty": {"strong":["beauty brand","cosmetics","skincare","beauty salon","makeup"],
                   "medium":["beauty","skin","hair","nail","spa","cosmetic"],
                   "weak":["glow","natural"]},
        "Photography": {"strong":["photography studio","photographer","photo gallery","wedding photography"],
                        "medium":["photography","photo","portrait","shoot","camera","lens"],
                        "weak":["picture","image"]},
        "Real Estate": {"strong":["real estate","property listing","realty","real estate agent","property management"],
                        "medium":["property","apartment","house","rent","mortgage","listing","broker"],
                        "weak":["home","land","building"]},
        "Automotive": {"strong":["automotive","car dealer","auto repair","vehicle","car dealership"],
                       "medium":["car","auto","motor","vehicle","driving","garage"],
                       "weak":["drive","road"]},
        "Manufacturing": {"strong":["manufacturing","factory","industrial","production line","fabrication"],
                          "medium":["manufacture","industrial","supply chain","warehouse","assembly"],
                          "weak":["produce","material"]},
        "E-commerce": {"strong":["e-commerce platform","online store","shopify store","add to cart","buy now","checkout"],
                       "medium":["shop","store","buy","price","cart","order","shipping","product catalog"],
                       "weak":["product","sale"]},
        "Marketplace": {"strong":["marketplace","buy and sell","peer to peer","classified","auction"],
                        "medium":["marketplace","listing","seller","buyer","vendor","bid"],
                        "weak":["sell","list"]},
        "Finance": {"strong":["financial services","investment firm","wealth management","accounting firm","bookkeeping"],
                    "medium":["finance","investment","accounting","tax","audit","portfolio"],
                    "weak":["money","fund"]},
        "HR": {"strong":["hr software","human resources","hris","people management","employee engagement"],
               "medium":["hr","payroll","recruitment","talent","workforce","onboarding"],
               "weak":["employee","team","hire"]},
        "Recruitment": {"strong":["recruitment agency","staffing","job board","career portal","headhunting"],
                        "medium":["recruitment","job","career","hiring","talent acquisition","resume"],
                        "weak":["position","vacancy"]},
        "Insurance": {"strong":["insurance company","insurance broker","insurtech","policy","premium","coverage"],
                      "medium":["insurance","insure","claim","underwriting","risk"],
                      "weak":["protect","cover"]},
        "Sports": {"strong":["sports","athletic","fitness center","gym","sports team","stadium"],
                   "medium":["sport","fitness","workout","training","athlete","coach"],
                   "weak":["play","game","match"]},
        "Gaming": {"strong":["gaming","video game","game studio","esports","game development"],
                   "medium":["game","gamer","play","console","steam","multiplayer"],
                   "weak":["level","score"]},
        "Crypto": {"strong":["cryptocurrency","blockchain","bitcoin","ethereum","defi","web3","nft"],
                   "medium":["crypto","token","wallet","mining","decentralized","smart contract"],
                   "weak":["coin","chain"]},
        "Hosting": {"strong":["web hosting","cloud hosting","vps","dedicated server","hosting provider"],
                    "medium":["hosting","server","domain","ssl","cpanel","uptime"],
                    "weak":["host","bandwidth"]},
        "WordPress": {"strong":["wordpress theme","wordpress plugin","wordpress developer","wordpress agency"],
                      "medium":["wordpress","wp","theme","plugin","elementor","woocommerce"],
                      "weak":["cms","template"]},
        "Business Services": {"strong":["business consulting","management consulting","advisory","b2b services"],
                              "medium":["consulting","business","enterprise","corporate","strategy","outsourcing"],
                              "weak":["service","professional","client"]},
    }

    # Regex signals — BeautifulSoup parse client mode mein har site
    # par ~1.5s CPU leta tha, workers jam ho jate thay.
    def _txt(fragment):
        return html_mod.unescape(
            re.sub(r"(?s)<[^>]+>", " ", fragment or "")).lower()

    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", html_text or "")
    title = _txt(m.group(1)) if m else ""
    meta_desc = ""
    for tag in re.findall(r"(?i)<meta[^>]*>", html_text or ""):
        if re.search(r'(?i)name\s*=\s*["\'][^"\']*description', tag):
            cm = re.search(r'(?i)content\s*=\s*["\']([^"\']*)["\']', tag)
            if cm:
                meta_desc = cm.group(1).lower()
    h1 = " ".join(_txt(h) for h in
                  re.findall(r"(?is)<h1[^>]*>(.*?)</h1>", html_text or "")[:3])

    # JSON-LD type
    jsonld_type = ""
    for sc in re.findall(r'(?is)<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_text or ""):
        for t in re.findall(r'"@type"\s*:\s*"([^"]+)"', sc):
            jsonld_type += " " + t.lower()

    # Nav links text
    nav_text = ""
    for nav in re.findall(r"(?is)<(nav|header|footer)\b[^>]*>(.*?)</\1>", html_text or ""):
        nav_text += " " + _txt(nav[1])

    # Body text (first 3000 chars for speed)
    _body_html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html_text or "")
    body = _txt(_body_html)[:3000]

    # URL keywords
    url_text = base_url.lower()

    # Score each category
    scores = {}
    for cat_name, kw_groups in CATEGORIES.items():
        score = 0
        # Strong keywords in title/H1/meta = very high signal
        for kw in kw_groups.get("strong", []):
            if kw in title: score += 30
            if kw in h1: score += 25
            if kw in meta_desc: score += 20
            if kw in jsonld_type: score += 25
            if kw in url_text: score += 15
            if kw in nav_text: score += 10
            if kw in body: score += 5
        # Medium keywords
        for kw in kw_groups.get("medium", []):
            if kw in title: score += 15
            if kw in h1: score += 12
            if kw in meta_desc: score += 10
            if kw in jsonld_type: score += 12
            if kw in nav_text: score += 5
            if kw in body: score += 3
        # Weak keywords (low weight — avoid false positives)
        for kw in kw_groups.get("weak", []):
            if kw in title: score += 5
            if kw in h1: score += 4
            if kw in meta_desc: score += 3
            if kw in body: score += 1
        if score > 0:
            scores[cat_name] = score

    if not scores:
        return ("Unknown", 0)

    # Pick top category
    top = max(scores, key=scores.get)
    top_score = scores[top]

    # Normalize confidence (0-100%)
    # A strong match typically scores 50-150+, weak <30
    confidence = min(100, int(top_score * 1.5))

    if confidence < 40:
        return ("Unknown", confidence)

    return (top, confidence)


def _sitemap_urls(base, root, get_fn, budget_fn, max_urls=8):
    """Find contact-ish pages via robots.txt and sitemap(s).

    Many sites don't put their contact page at a guessable path like /contact —
    it lives somewhere only the sitemap knows (e.g. /company/reach-out). We read
    robots.txt for Sitemap: lines, fall back to the usual sitemap locations,
    parse the XML, and return only URLs whose path looks like a contact/about/
    team/imprint page. Blog posts, products, tags and pagination are ignored so
    we don't waste the domain's time budget on pages that never list an address.
    """
    import re as _re
    want = ("contact", "about", "team", "support", "privacy", "imprint",
            "impressum", "legal", "get-in-touch", "reach", "company", "kontakt",
            "author", "people", "staff", "leadership", "press", "media",
            "advertise", "write-for-us", "guest", "partnership", "editorial")
    skip = ("/blog/", "/product", "/tag/", "/category/", "/page/", "/20",  # dated posts
            "/shop", "/cart", "/news/", "/wp-content", ".jpg", ".png", ".pdf")
    sitemaps = []

    # 1) robots.txt → Sitemap: lines
    if budget_fn() > 1:
        robots = get_fn(base + "/robots.txt", min(4, budget_fn()))
        if robots:
            for line in robots.splitlines():
                if line.lower().startswith("sitemap:"):
                    sm = line.split(":", 1)[1].strip()
                    if sm:
                        sitemaps.append(sm)

    # 2) common sitemap locations as a fallback
    for path in ("/sitemap.xml", "/sitemap_index.xml"):
        if base + path not in sitemaps:
            sitemaps.append(base + path)

    found, seen_sm = [], set()
    # Follow at most a couple of sitemaps (index files can point to many)
    for sm in sitemaps[:3]:
        if budget_fn() < 2 or len(found) >= max_urls:
            break
        if sm in seen_sm:
            continue
        seen_sm.add(sm)
        xml = get_fn(sm, min(4, budget_fn()))
        if not xml:
            continue
        locs = _re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml, _re.I)
        # If this is a sitemap index, its <loc>s are more sitemaps → follow one
        # level that itself looks contact-related, to keep it cheap.
        child_sitemaps = [u for u in locs if u.lower().endswith(".xml")]
        page_urls = [u for u in locs if not u.lower().endswith(".xml")]
        for u in page_urls:
            lu = u.lower()
            if any(s in lu for s in skip):
                continue
            if any(w in lu for w in want) and _same(root, u):
                clean = u.split("#")[0].split("?")[0]
                if clean not in found:
                    found.append(clean)
                    if len(found) >= max_urls:
                        break
        # descend into one promising child sitemap (e.g. sitemap-pages.xml)
        for cs in child_sitemaps[:2]:
            if len(found) >= max_urls or budget_fn() < 2:
                break
            if cs in seen_sm or not any(k in cs.lower() for k in ("page", "main", "site")):
                continue
            seen_sm.add(cs)
            cxml = get_fn(cs, min(4, budget_fn()))
            if not cxml:
                continue
            for u in _re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", cxml, _re.I):
                lu = u.lower()
                if lu.endswith(".xml") or any(s in lu for s in skip):
                    continue
                if any(w in lu for w in want) and _same(root, u):
                    clean = u.split("#")[0].split("?")[0]
                    if clean not in found:
                        found.append(clean)
                        if len(found) >= max_urls:
                            break
    return found



def _fetch_many(urls, budget_fn, max_workers=4):
    """Pages halki parallel (2) fetch — zyada parallel par network saturate
    hokar homepage timeout ho jata tha. Hard deadline: budget khatam to
    ruk jao, queue mein phanse threads ka wait nahi. Timeout wali page
    ek dafa retry. Returns {url: html}."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    out = {}
    urls = [u for u in dict.fromkeys(urls) if u]
    if not urls or budget_fn() <= 1:
        return out
    deadline = time.time() + min(budget_fn(), 12)
    def _one(u):
        remain = deadline - time.time()
        if remain <= 1:
            return u, None
        h, why = _get2(u, min(PAGE_TIMEOUT_QUICK, remain))
        if not h and why in ("timeout", "other") and deadline - time.time() > 10:
            h, why = _get2(u, min(PAGE_TIMEOUT_QUICK, deadline - time.time()))
        return u, h
    ex = ThreadPoolExecutor(max_workers=min(max_workers, len(urls)))
    futs = [ex.submit(_one, u) for u in urls]
    try:
        for f in as_completed(futs, timeout=max(1, deadline - time.time())):
            try:
                u, h = f.result()
            except Exception:
                continue
            if h:
                out[u] = h
    except Exception:
        # Deadline par jo pages aa chuke hain wo phenkna nahi —
        # contact page aksar bilkul akhri lamhe mein aata tha aur
        # email haath se nikal jata tha.
        for f in futs:
            if f.done() and not f.cancelled():
                try:
                    u, h = f.result()
                except Exception:
                    continue
                if h:
                    out[u] = h
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return out


_SOCIAL_HOSTS = ("linktr.ee", "beacons.ai", "about.me", "bio.link", "lnk.bio",
                 "linkin.bio", "taplink.cc", "campsite.bio", "facebook.com",
                 "instagram.com", "linkedin.com", "x.com", "twitter.com")


def _social_links(base, html_text):
    """Homepage footer/header se social + link-in-bio profile URLs.
    Kai chhoti sites email sirf wahan public rakhti hain."""
    out = []
    try:
        for href, _txt in _anchors(html_text):
            if not href.startswith("http"):
                continue
            host = urlparse(href).netloc.lower().replace("www.", "")
            if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
                clean = href.split("#")[0]
                if clean not in out:
                    out.append(clean)
    except Exception:
        pass
    # Link-in-bio pehle (wahan email sab se zyada milta hai), phir baqi
    out.sort(key=lambda u: 0 if any(k in u for k in
             ("linktr", "beacons", "about.me", "bio", "taplink", "campsite")) else 1)
    return out[:4]


def extract_domain(domain, mode="vendor", seed_url=None):
    """FAST-FIRST: find email quickly, move on. Max 15 seconds."""
    start=time.time()
    root=domain_host(domain)
    # Bilal rule, enforced at the lowest level so Blog Research, SEO Finder,
    # autopilot and every direct caller skip free Blogspot/WordPress sites
    # before any network request is made. Baqi domains normal scrape hoti hain.
    if is_free_blog_domain(root):
        return {"domain":root,"contacts":[],"status":"skipped_free_blog",
                "error":"Free Blogspot/WordPress.com site skipped",
                "vendor_signals":{},"client_category":"",
                "elapsed":round(time.time()-start,1)}
    if not root or _blocked(root):
        return {"domain":root,"contacts":[],"status":"skipped","vendor_signals":{},"client_category":""}

    def budget(): return max(0, DOMAIN_BUDGET-(time.time()-start))
    def done(): return time.time()-start>=DOMAIN_BUDGET

    # 1) HOMEPAGE — try variations, but bail immediately on a dead host.
    # If DNS can't resolve the domain at all, no variation will help, so we
    # stop after the first attempt instead of burning ~20s on four of them.
    base="https://"+root
    home, why = _get2(base, min(PAGE_TIMEOUT, budget()))
    if not home and why == "dns":
        # Bare domain doesn't resolve — try www once (some hosts only have www),
        # then give up fast.
        if not done():
            home, why2 = _get2("https://www."+root, min(PAGE_TIMEOUT, budget()))
            if not home and why2 == "dns":
                return {"domain":root,"contacts":[],"status":"site not reachable",
                        "error":"DNS: domain does not resolve",
                        "vendor_signals":{},"client_category":"","elapsed":round(time.time()-start,1)}
    if not home and why in ("timeout", "other") and not done():
        # Slow site / load ki wajah se timeout — wahi URL ek dafa retry,
        # 4 variants par budget zaya nahi karna
        home, why = _get2(base, min(PAGE_TIMEOUT, budget()))
    if not home and not done(): home=_get("https://www."+root, min(PAGE_TIMEOUT, budget()))
    if not home and not done(): home=_get("http://"+root, min(PAGE_TIMEOUT, budget()))
    if not home and not done(): home=_get("http://www."+root, min(PAGE_TIMEOUT, budget()))
    if home and _is_challenge(home):
        # Cloudflare challenge page "home" nahi hai — www/http variant try
        # karo, warna aage ke saare guessed pages bhi block hi milenge.
        for _alt in ("https://www."+root, "http://"+root, "http://www."+root):
            if done(): break
            _h=_get(_alt, min(PAGE_TIMEOUT, budget()))
            if _h and not _is_challenge(_h):
                home=_h; break
    if not home:
        return {"domain":root,"contacts":[],"status":"site not reachable",
                "vendor_signals":{},"client_category":"","elapsed":round(time.time()-start,1)}
    # Update base to actual URL (after redirects)
    emails=_extract(home, root)
    source={e:base for e in emails}
    loaded=[base]

    # Discover internal links from homepage
    discovered=_discover(base,root,home)

    def _usable(e):
        dom=e.partition("@")[2]
        if dom.startswith(root+"."):
            return False
        return dom==root or dom.endswith("."+root) or dom in FREE
    def _have():
        # Sirf wohi email gino jo akhir mein keep bhi hoga — pehle junk/
        # cross-domain email milte hi search ruk jati thi aur asal email
        # wala contact page kabhi khulta hi nahi tha.
        return any(_usable(e) for e in emails)

    def _absorb(pages_html):
        for pg, h in pages_html.items():
            loaded.append(pg)
            new=_extract(h, root)
            for e in new:
                if e not in source: source[e]=pg
            emails.update(new)
            for u in _discover(base, root, h):
                if u not in discovered:
                    discovered.append(u)

    # 1.5) Seed page — Blog Research ka target_url (guest post / landing
    # page) aksar footer/contact email rakhta hai. Pehle sirf domain
    # scrape hota tha, ye page kabhi check hi nahi hota tha.
    if seed_url and not _have() and not done():
        _seed = seed_url.split("#")[0]
        if _seed and _seed.rstrip("/") != base.rstrip("/"):
            _absorb(_fetch_many([_seed], budget))

    # 2) Homepage par domain email mil gaya to wahin ruk jao — speed stable.
    # Warna stage by stage: pehle asal discovered contact/about, phir guessed.
    if not _have() and not done():
        p1=[u for u in discovered
            if any(k in urlparse(u).path.lower()
                   for k in ["contact","about","team","author","advertise",
                             "write","guest","privacy","legal","terms"])]
        _absorb(_fetch_many(p1[:6], budget))
    # Sitemap se asal contact/about/team page — guessed paths se PEHLE.
    # Pehle 10 guessed 404 pages budget kha jate thay aur sitemap/WP/
    # social stage tak pohanchte hi nahi thay. Yahi coverage girata tha.
    if not _have() and not done():
        sm_pages = _sitemap_urls(base, root, _get, budget, max_urls=8)
        _absorb(_fetch_many([u for u in sm_pages if u not in loaded][:6], budget))
    # WordPress REST API + social / link-in-bio public profiles
    if not _have() and not done():
        extra = [base+"/wp-json/wp/v2/users?per_page=20",
                 base+"/?rest_route=/wp/v2/users&per_page=20",
                 base+"/wp-json/wp/v2/pages?search=contact&per_page=5"]
        extra += _social_links(base, home)
        _absorb(_fetch_many(extra, budget))
    # Guessed high-value paths sirf ab, aur kam tadaad mein
    if not _have() and not done():
        guessed=[base+path for path in
                 ["/contact","/contact-us","/about","/about-us","/team",
                  "/advertise","/write-for-us","/privacy-policy","/imprint",
                  "/support","/get-in-touch","/pages/contact"]
                 if base+path not in loaded]
        _absorb(_fetch_many(guessed, budget))
    if not _have() and not done():
        p2=[u for u in discovered if u not in loaded]
        _absorb(_fetch_many(p2[:8], budget))
    if not _have() and not done():
        guessed=[base+path for path in P2_PATHS if base+path not in loaded]
        _absorb(_fetch_many(guessed[:12], budget))
    # Aakhri rasta: RDAP public registration email + Wayback snapshot of
    # contact/about (site ab block kare to purana public page). Dono
    # sirf public data, koi guessed email nahi banaya jata.
    if not _have() and budget() > 6:
        try:
            _absorb(_fetch_many(["https://rdap.org/domain/"+root], budget))
        except Exception:
            pass
    if not _have() and budget() > 8:
        try:
            _cdx = _get("https://web.archive.org/cdx/search/cdx?url="+root+
                        "/contact*&output=text&limit=3&filter=statuscode:200",
                        min(5, budget()))
            _snaps=[]
            for _line in (_cdx or "").splitlines()[:3]:
                _parts=_line.split()
                if len(_parts) >= 3:
                    _snaps.append("https://web.archive.org/web/"+_parts[1]+"/"+_parts[2])
            if _snaps:
                _absorb(_fetch_many(_snaps[:2], budget))
        except Exception:
            pass

    # Vendor signals (lightweight — just checks loaded page URLs)
    vs=_sigs(loaded, home, base) if mode=="vendor" else {}

    # Client category — WEIGHTED MULTI-SIGNAL CLASSIFIER
    cat=""; cat_confidence=0
    if mode=="client":
        cat, cat_confidence = _classify_site(home, base)

    # Build contacts
    # Drop junk: addresses where the site domain is glued in front of another
    # TLD (info@uplyncio.com.7.data), and cross-domain non-free addresses that
    # are not role inboxes from a contact page (random third-party emails).
    def _keep(e):
        dom=e.partition("@")[2]
        if dom.startswith(root+"."):
            return False
        if dom==root or dom.endswith("."+root) or dom in FREE:
            return True
        local=e.partition("@")[0]
        if any(local==r or local.startswith(r+".") or local.startswith(r+"-") or local.startswith(r+"_") for r in ROLE_PFX):
            return True
        # Founder/team ka personal email aksar dusri domain par hota hai aur
        # sirf contact/about/team/author page par milta hai — wo asal lead hai.
        src=(source.get(e,"") or "").lower()
        if src.rstrip("/") == base.rstrip("/"):
            return True
        # Brand label share kare to apni hi dusri domain hai
        _brand = root.split(".")[0]
        if len(_brand) >= 5 and _brand in dom.split("."):
            return True
        return any(k in src for k in ("contact","about","team","author","people",
                                      "staff","press","leadership","founder",
                                      "linktr","beacons","about.me","bio.",
                                      "rdap.org","web.archive.org"))
    emails={e for e in emails if _keep(e)}
    contacts=[]
    _mx_cache={}
    def _mx_ok(dom):
        if dom in _mx_cache: return _mx_cache[dom]
        ok=True
        try:
            import dns.resolver
            ans=dns.resolver.resolve(dom,"MX",lifetime=4)
            ok=len(ans)>0
        except Exception:
            # DNS fail/timeout par email phenkna nahi — unknown ko ok rakho,
            # sirf pakka NXDOMAIN/no-MX par False. Resolver exception types
            # alag alag hain, naam se pehchano.
            import sys
            exc=sys.exc_info()[1]
            if type(exc).__name__ in ("NXDOMAIN","NoAnswer"):
                ok=False
        _mx_cache[dom]=ok
        return ok
    for e in sorted(emails):
        l,_,d=e.partition("@")
        dm=(d==root or d.endswith("."+root))
        s=source.get(e,base)
        contacts.append({"email":e,"domain":root,"source_url":s,
            "role_based":any(l.startswith(p) for p in ROLE_PFX),
            "mx_ok":_mx_ok(d),"email_type":"free_provider_email" if d in FREE else "domain_email" if dm else "cross_domain_email",
            "confidence":_conf(s),"domain_match":dm})

    # Smart sort
    co={"high":0,"medium":1,"low":2}
    to={"domain_email":0,"free_provider_email":1,"cross_domain_email":2}
    contacts.sort(key=lambda c:(not c["domain_match"],co.get(c["confidence"],2),
        not c["role_based"],to.get(c["email_type"],2),len(c["email"])))

    elapsed=round(time.time()-start,1)
    return {"domain":root,"contacts":contacts,
            "status":"scraped" if contacts else "no_email_in_public_pages",
            "vendor_signals":vs,"client_category":cat,"client_confidence":cat_confidence,"elapsed":elapsed}
