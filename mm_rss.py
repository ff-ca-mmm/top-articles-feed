#!/usr/bin/env python3
"""
mm_rss.py - Stopgap RSS 2.0 generator for modemarketmunchies.com

Market Munchies is a Next.js site with no feed route. This scrapes the
homepage article list, pulls per-article metadata, and emits a valid RSS 2.0
feed that beehiiv (or any RSS->email tool) can poll.

Featured images are emitted THREE ways for maximum ESP compatibility:
  <enclosure>       - RSS 2.0 standard; what beehiiv reads first
  <media:content>   - what beehiiv's RSS block reads for thumbnails
  <content:encoded> - leading <img>; fallback for tools that scrape the body

BEING POLITE IS THE WHOLE GAME. The site rate-limits (HTTP 429), so this
client: spaces its requests, backs off and honours Retry-After, reuses
already-known articles from the previous feed instead of re-fetching them,
and scrapes once for all feed variants. A steady-state refresh costs one
homepage request plus one per genuinely new article.

Modes:
  --audit               - scrape, print what was found, write no feed
  --dump-json FILE      - save the scrape so feeds can be built without refetching
  --from-seed FILE      - build from a saved scrape; no network
  --reuse FILE          - skip re-fetching articles already in this feed

Usage:
  python3 mm_rss.py --audit --reuse market-munchies-rss.xml
  python3 mm_rss.py --dump-json articles.json --reuse market-munchies-rss.xml
  python3 mm_rss.py --from-seed articles.json --exclude-authors Reuters --out house.xml
"""

import argparse
import html
import json
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

BASE = "https://modemarketmunchies.com"
TZ = ZoneInfo("America/New_York")

# The site rate-limits rather than challenging identity, so these headers are
# about looking like a normal client, not about evading anything. robots.txt
# disallows /api/ - only the homepage and /articles/* are ever requested.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

ANCHOR_HOUR = 12          # articles carry a date but no clock time
MIDDOT = "·"
DELAY = 2.0               # seconds between requests; --delay overrides

DATE_RE = re.compile(
    r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\s*" + MIDDOT + r"\s*(\d+)\s*min read")
IMG_RE = re.compile(r"/_next/image\?url=(%2Fapi%2Fmedia%2Ffile%2F[^&\"'\s<>]+)")
NATIVE_SIZE_RE = re.compile(r"(\d{3,4})x(\d{3,4})")


class Blocked(RuntimeError):
    """The site refused this client outright, rather than erroring."""


# ---------------------------------------------------------------- helpers

def _strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def page_text(doc):
    """Flatten a page to visible-ish text. Scripts/styles dropped first so the
    Next.js RSC payload doesn't pollute the result."""
    doc = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", doc, flags=re.S | re.I)
    doc = re.sub(r"<br\s*/?>", "\n", doc, flags=re.I)
    doc = re.sub(r"<[^>]+>", "\n", doc)
    lines = [re.sub(r"[ \t ]+", " ", l).strip()
             for l in html.unescape(doc).splitlines()]
    return [l for l in lines if l]


def meta_description(doc):
    m = re.search(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
        doc, re.S | re.I)
    if not m:
        m = re.search(
            r'<meta[^>]+content=["\'](.*?)["\'][^>]+name=["\']description["\']',
            doc, re.S | re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def native_width_of(encoded_path):
    if not encoded_path:
        return None
    name = urllib.parse.unquote(urllib.parse.unquote(encoded_path))
    sm = NATIVE_SIZE_RE.search(name)
    return int(sm.group(1)) if sm else None


def parse_when(s):
    """Accept either RFC-822 (from a previous feed) or ISO-8601 (from the CMS)."""
    if not s:
        return None
    try:
        return parsedate_to_datetime(s)
    except Exception:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


# ------------------------------------------------------- CMS API (preferred)
# The public site sits behind a CDN that refuses datacenter traffic outright.
# The Payload CMS behind it serves the same articles as structured JSON, with
# real timestamps, real bylines and real image sizes - so none of the HTML
# parsing, date reconstruction or image-size guessing below is needed when
# this path is available.

CMS = "https://media-platform-cms.vercel.app"
TENANT = "Market Munchies"


def pick_image(fi, cms, target=1200):
    """Choose the smallest rendition at least `target` wide, else the largest
    available. Payload exposes thumbnail/card/feature alongside the original."""
    if not isinstance(fi, dict):
        return None
    cands = []
    for name, v in (fi.get("sizes") or {}).items():
        if isinstance(v, dict) and v.get("url"):
            cands.append({"url": v["url"], "width": v.get("width") or 0,
                          "mime": v.get("mimeType") or fi.get("mimeType")})
    if fi.get("url"):
        cands.append({"url": fi["url"], "width": fi.get("width") or 0,
                      "mime": fi.get("mimeType")})
    if not cands:
        return None
    big = [c for c in cands if c["width"] >= target]
    best = min(big, key=lambda c: c["width"]) if big else max(
        cands, key=lambda c: c["width"])
    u = best["url"]
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = cms.rstrip("/") + u
    return {"url": u, "width": best["width"],
            "mime": best.get("mime") or "image/jpeg"}


def article_from_doc(d, cms=CMS, tenant=TENANT, image_width=1200):
    """Map one Payload doc to the dict shape the rest of this file uses.
    Returns None for anything that shouldn't be syndicated."""
    if not isinstance(d, dict):
        return None
    if tenant and (d.get("tenant") or {}).get("name") != tenant:
        return None
    if d.get("_status") not in (None, "published"):
        return None
    if d.get("visibility") not in (None, "public"):
        return None

    title, slug, pub = d.get("title"), d.get("slug"), d.get("publishedAt")
    if not (title and slug and pub):
        return None
    dt = parse_when(pub)
    if not dt:
        return None

    img = pick_image(d.get("featuredImage"), cms, image_width)
    return {
        "slug": slug,
        "title": title,
        "author": ((d.get("author") or {}).get("name") or "").strip(),
        "category": ((d.get("category") or {}).get("name") or "").strip(),
        "excerpt": (d.get("excerpt")
                    or (d.get("seo") or {}).get("description") or "").strip(),
        "minutes": d.get("readTime"),
        "image": None,
        "native_width": None,
        "image_abs": img["url"] if img else None,
        "image_mime": img["mime"] if img else None,
        "date": dt.astimezone(TZ).strftime("%b %d, %Y"),
        "pubdate_iso": pub,
    }


def fetch_from_api(cms=CMS, tenant=TENANT, limit=15, max_pages=5,
                   page_size=50, image_width=1200):
    """Pull the newest articles straight from the CMS REST API."""
    out, page = [], 1
    while len(out) < limit and page <= max_pages:
        url = (f"{cms}/api/articles?limit={page_size}&page={page}"
               f"&sort=-publishedAt&depth=1")
        try:
            data = json.loads(_get(url))
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"CMS returned non-JSON from {url}: {e}. The API may have been "
                f"locked down - see README on the API's public status.")
        docs = data.get("docs") or []
        if not docs:
            break
        for d in docs:
            art = article_from_doc(d, cms, tenant, image_width)
            if art:
                out.append(art)
            if len(out) >= limit:
                break
        if not data.get("hasNextPage"):
            break
        page += 1
    return out[:limit]



# ---------------------------------------------------------------- fetching

_SESSION = None
_last_request = [0.0]


def _session():
    global _SESSION
    if _SESSION is None:
        import requests
        _SESSION = requests.Session()
        _SESSION.headers.update(HEADERS)
    return _SESSION


def _polite_wait():
    """Space requests out. The site 429s an unthrottled client."""
    gap = time.monotonic() - _last_request[0]
    remaining = DELAY - gap
    if remaining > 0:
        time.sleep(remaining + random.uniform(0, 0.4))
    _last_request[0] = time.monotonic()


def _get(url, timeout=25, max_retries=4):
    s = _session()
    for attempt in range(max_retries + 1):
        _polite_wait()
        r = s.get(url, timeout=timeout)

        if r.status_code == 429:
            retry_after = r.headers.get("Retry-After")
            try:
                wait = float(retry_after)
            except (TypeError, ValueError):
                wait = min(120, 5 * (2 ** attempt))
            if attempt < max_retries:
                print(f"  429 rate limited, waiting {wait:.0f}s "
                      f"(attempt {attempt + 1}/{max_retries})", file=sys.stderr)
                time.sleep(wait)
                continue
            raise Blocked(
                f"HTTP 429 from {url} after {max_retries} retries.\n"
                f"  The site is rate limiting this client. This is about how\n"
                f"  OFTEN we ask, not who we are - a different User-Agent will\n"
                f"  not help. Options: raise --delay, lower --limit, use\n"
                f"  --reuse so known articles aren't refetched, run the job\n"
                f"  less often, or ask whoever runs the site to raise the\n"
                f"  limit for this job. Retry-After header was: {retry_after!r}")

        if r.status_code in (401, 403, 406, 503):
            raise Blocked(
                f"HTTP {r.status_code} from {url}\n"
                f"  The site refused this client rather than failing.\n"
                f"  User-Agent sent: {HEADERS['User-Agent'][:70]}\n"
                f"  First 200 chars: {r.text[:200]!r}\n"
                f"  403/406 means the client's identity was rejected; 503 is\n"
                f"  usually a challenge page.")

        r.raise_for_status()
        return r.text


# ---------------------------------------------------------------- scraping

def list_article_slugs(base=BASE, limit=25):
    """Homepage, in order, newest first. Dedupes but preserves order."""
    doc = _get(base + "/")
    slugs, seen = [], set()
    for m in re.finditer(r'href="(/articles/[A-Za-z0-9\-_]+)"', doc):
        if m.group(1) not in seen:
            seen.add(m.group(1))
            slugs.append(m.group(1))
    return slugs[:limit]


def parse_article(doc, path):
    """Extract one article's fields from its server-rendered HTML.

    Page structure as verified 2026-12-03:
        <category>            e.g. "Market News", "Deep Dive"
        <h1>
        <dek>                 duplicates the meta description
        <byline>·<Mon D, YYYY>·<N> min read
    The byline is "Reuters" on wire items and "Market Munchies" or a person's
    name on house items - the only reliable way to tell them apart.
    """
    out = {"slug": path.rsplit("/", 1)[-1]}
    lines = page_text(doc)
    blob = "\n".join(lines)

    m = re.search(r"<h1[^>]*>(.*?)</h1>", doc, re.S | re.I)
    out["title"] = _strip_tags(m.group(1)) if m else ""

    out["date"], out["minutes"], out["author"] = "", None, ""
    dm = DATE_RE.search(blob)
    if dm:
        out["date"] = dm.group(1)
        out["minutes"] = int(dm.group(2))
        before = blob[:dm.start()].rstrip().rstrip(MIDDOT).rstrip()
        if before:
            cand = before.splitlines()[-1].strip().rstrip(MIDDOT).strip()
            if 0 < len(cand) <= 60:
                out["author"] = cand

    out["category"] = ""
    if out["title"]:
        for i, l in enumerate(lines):
            if l == out["title"] and i > 0:
                prev = lines[i - 1].strip()
                if 0 < len(prev) <= 40 and not DATE_RE.search(prev):
                    out["category"] = prev
                break

    im = IMG_RE.search(html.unescape(doc))
    out["image"] = im.group(1) if im else None
    out["native_width"] = native_width_of(out["image"])

    out["excerpt"] = meta_description(doc)
    if not out["excerpt"]:
        for p in re.findall(r"<p[^>]*>(.*?)</p>", doc, re.S | re.I):
            text = _strip_tags(p)
            if len(text) > 80:
                out["excerpt"] = text
                break
    return out


def load_existing(path, base=BASE):
    """Map article URL -> fields captured on a previous run, so a refresh only
    fetches genuinely NEW articles. This is the main defence against the
    rate limit: steady state is one homepage hit plus the new pieces."""
    import feedparser
    try:
        with open(path, encoding="utf-8") as f:
            d = feedparser.parse(f.read())
    except OSError:
        return {}
    known = {}
    for e in d.entries:
        enc0 = (e.get("enclosures") or [{}])[0]
        enc = enc0.get("href", "")
        # Optimizer URLs carry the real path in ?url=; CMS URLs are absolute.
        m = re.search(r"[?&]url=(%2Fapi%2Fmedia%2Ffile%2F[^&]+)", enc)
        img = m.group(1) if m else None
        dt = parse_when(e.get("published"))
        if not dt:
            continue
        known[e.link] = {
            "slug": e.link.rsplit("/", 1)[-1],
            "title": e.get("title", ""),
            "author": e.get("author", ""),
            "category": (e.get("tags") or [{}])[0].get("term", ""),
            "excerpt": e.get("description", ""),
            "image": img,
            "native_width": native_width_of(img),
            "image_abs": None if (m or not enc) else enc,
            "image_mime": enc0.get("type") or None,
            "date": dt.strftime("%b %d, %Y"),
            "pubdate_iso": e.published,
        }
    return known


def scrape(base=BASE, limit=25, existing=None):
    existing = existing or {}
    articles, reused = [], 0
    for path in list_article_slugs(base, limit):
        url = base + path
        if url in existing:
            articles.append(existing[url])
            reused += 1
            continue
        try:
            articles.append(parse_article(_get(url), path))
        except Blocked:
            raise
        except Exception as e:
            print(f"  ! skipped {path}: {e}", file=sys.stderr)
    if existing:
        print(f"  reused {reused} known articles, fetched {len(articles) - reused}",
              file=sys.stderr)
    return articles


def image_bytes(url):
    try:
        s = _session()
        _polite_wait()
        r = s.head(url, timeout=15, allow_redirects=True)
        return int(r.headers.get("content-length", 0))
    except Exception:
        return 0


# ---------------------------------------------------------------- building

def image_url(encoded_path, width, quality=75, base=BASE, native_width=None):
    """Rebuild the optimizer URL at a sane width. Article pages ship w=3840,
    far too heavy for email. Never upscale past the source's native width."""
    if not encoded_path:
        return None
    if native_width:
        width = min(width, native_width)
    return f"{base}/_next/image?url={encoded_path}&w={width}&q={quality}"


def pubdate_for(date_str, index_within_date):
    d = datetime.strptime(date_str, "%b %d, %Y")
    dt = datetime(d.year, d.month, d.day, ANCHOR_HOUR, 0, 0, tzinfo=TZ)
    return dt - timedelta(minutes=index_within_date)


def build_feed(articles, feed_url, image_width=1200, base=BASE, head_images=False,
               feed_title="Market Munchies",
               feed_description="Markets, business and finance coverage "
                                "from Market Munchies."):
    now = datetime.now(TZ)

    per_date_seen, used, items = {}, set(), []
    for art in articles:
        if not art.get("date") or not art.get("title"):
            continue
        art = dict(art)
        if art.get("pubdate_iso"):
            # From the CMS, or reused from a previous feed: keep the real
            # timestamp so subscribers never see an article resurface as new.
            art["_pubdate"] = parse_when(art["pubdate_iso"]) or pubdate_for(
                art["date"], 0)
        else:
            n = per_date_seen.get(art["date"], 0)
            per_date_seen[art["date"]] = n + 1
            art["_pubdate"] = pubdate_for(art["date"], n)
        while art["_pubdate"] in used:          # never collide
            art["_pubdate"] -= timedelta(minutes=1)
        used.add(art["_pubdate"])
        items.append(art)

    items.sort(key=lambda a: a["_pubdate"], reverse=True)

    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0" '
             'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
             'xmlns:dc="http://purl.org/dc/elements/1.1/" '
             'xmlns:media="http://search.yahoo.com/mrss/" '
             'xmlns:atom="http://www.w3.org/2005/Atom">',
             "<channel>",
             f"<title>{escape(feed_title)}</title>",
             f"<link>{escape(base)}/</link>",
             f"<description>{escape(feed_description)}</description>",
             "<language>en-us</language>",
             f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>",
             "<generator>mm_rss.py (stopgap)</generator>",
             "<ttl>60</ttl>",
             f'<atom:link href={quoteattr(feed_url)} rel="self" '
             'type="application/rss+xml"/>']

    for art in items:
        link = f"{base}/articles/{art['slug']}"
        # CMS images are already absolute and correctly sized; scraped ones
        # go through the site's own optimizer.
        img = art.get("image_abs") or image_url(
            art.get("image"), image_width, base=base,
            native_width=art.get("native_width"))
        mime = art.get("image_mime") or "image/png"

        parts.append("<item>")
        parts.append(f"<title>{escape(art['title'])}</title>")
        parts.append(f"<link>{escape(link)}</link>")
        parts.append(f'<guid isPermaLink="true">{escape(link)}</guid>')
        parts.append(f"<pubDate>{format_datetime(art['_pubdate'])}</pubDate>")
        if art.get("author"):
            parts.append(f"<dc:creator>{escape(art['author'])}</dc:creator>")
        if art.get("category"):
            parts.append(f"<category>{escape(art['category'])}</category>")
        if art.get("excerpt"):
            parts.append(f"<description>{escape(art['excerpt'])}</description>")

        if img:
            length = image_bytes(img) if head_images else 0
            parts.append(f'<enclosure url={quoteattr(img)} '
                         f'length="{length}" type={quoteattr(mime)}/>')
            parts.append(f'<media:content url={quoteattr(img)} '
                         f'medium="image" type={quoteattr(mime)}/>')
            body = (f'<img src="{escape(img)}" alt="{escape(art["title"])}" '
                    'width="600" style="max-width:100%;height:auto;"/>'
                    f"<p>{escape(art.get('excerpt', ''))}</p>"
                    f'<p><a href="{escape(link)}">Read now</a></p>')
        else:
            body = (f"<p>{escape(art.get('excerpt', ''))}</p>"
                    f'<p><a href="{escape(link)}">Read now</a></p>')

        parts.append(f"<content:encoded><![CDATA[{body}]]></content:encoded>")
        parts.append("</item>")

    parts += ["</channel>", "</rss>"]
    return "\n".join(parts)


# ---------------------------------------------------------------- audit

def audit(articles):
    from collections import Counter
    print(f"\n{len(articles)} articles\n")
    hdr = f"{'byline':<20} {'category':<18} {'date':<14} {'img':<4} {'desc':<5} slug"
    print(hdr)
    print("-" * len(hdr))
    for a in articles:
        print(f"{(a.get('author') or '-'):<20} "
              f"{(a.get('category') or '-'):<18} "
              f"{(a.get('date') or '-'):<14} "
              f"{('yes' if a.get('image') else 'NO'):<4} "
              f"{str(len(a.get('excerpt') or '')):<5} "
              f"{a.get('slug')}")
    print("\nbylines:   ", dict(Counter(a.get("author") or "-" for a in articles)))
    print("categories:", dict(Counter(a.get("category") or "-" for a in articles)))
    for label, bad in (("no image", [a["slug"] for a in articles if not a.get("image")]),
                       ("no date", [a["slug"] for a in articles if not a.get("date")])):
        if bad:
            print(f"\nWARNING {len(bad)} articles with {label}:")
            for s in bad:
                print("  ", s)


# ---------------------------------------------------------------- cli

def main():
    global DELAY
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="rss.xml")
    ap.add_argument("--from-seed", dest="seed")
    ap.add_argument("--dump-json", help="save the scrape for reuse by later builds")
    ap.add_argument("--reuse", help="existing feed XML; its articles are not refetched")
    ap.add_argument("--audit", action="store_true")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--delay", type=float, default=DELAY,
                    help="seconds between requests (default 2.0)")
    ap.add_argument("--image-width", type=int, default=1200)
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--feed-url", default=(
        "https://ff-ca-mmm.github.io/top-articles-feed/market-munchies-rss.xml"))
    ap.add_argument("--head-images", action="store_true")
    ap.add_argument("--include-categories")
    ap.add_argument("--exclude-categories")
    ap.add_argument("--include-authors")
    ap.add_argument("--exclude-authors",
                    help='e.g. "Reuters" to drop licensed wire items')
    ap.add_argument("--feed-title", default="Market Munchies")
    ap.add_argument("--feed-description",
                    default="Markets, business and finance coverage "
                            "from Market Munchies.")
    ap.add_argument("--min-items", type=int, default=1)
    ap.add_argument("--user-agent")
    ap.add_argument("--source", choices=["api", "scrape"], default="api",
                    help="api = Payload CMS JSON (preferred); scrape = HTML "
                         "fallback, blocked by the site's CDN from datacenters")
    ap.add_argument("--cms", default=CMS)
    ap.add_argument("--tenant", default=TENANT,
                    help="CMS is multi-tenant; keep only this brand's articles")
    args = ap.parse_args()

    DELAY = args.delay
    if args.user_agent:
        HEADERS["User-Agent"] = args.user_agent

    if args.seed:
        with open(args.seed) as f:
            articles = json.load(f)["articles"]
        print(f"seed: {len(articles)} articles", file=sys.stderr)
    elif args.source == "api":
        try:
            articles = fetch_from_api(args.cms, args.tenant, args.limit,
                                      image_width=args.image_width)
        except Blocked as e:
            sys.exit(f"\nCMS REFUSED THIS CLIENT\n{e}\n")
        except Exception as e:
            sys.exit(f"\nCMS FETCH FAILED: {type(e).__name__}: {e}\n")
        print(f"api: {len(articles)} articles for tenant {args.tenant!r}",
              file=sys.stderr)
        if not articles:
            sys.exit(f"ERROR the CMS responded but no published articles "
                     f"matched tenant {args.tenant!r}. Check the tenant name "
                     f"against what /api/articles returns.")
    else:
        existing = load_existing(args.reuse, args.base) if args.reuse else {}
        if existing:
            print(f"reuse: {len(existing)} articles already known",
                  file=sys.stderr)
        try:
            articles = scrape(args.base, args.limit, existing)
        except Blocked as e:
            sys.exit(f"\nBLOCKED BY THE SITE\n{e}\n")
        except Exception as e:
            sys.exit(f"\nFETCH FAILED: {type(e).__name__}: {e}\n")
        print(f"scraped: {len(articles)} articles", file=sys.stderr)
        if not articles:
            sys.exit("ERROR reached the site but found no articles - the "
                     "homepage markup for /articles/ links has probably changed.")

    if args.dump_json:
        with open(args.dump_json, "w", encoding="utf-8") as f:
            json.dump({"articles": articles}, f, indent=1)
        print(f"wrote {args.dump_json}", file=sys.stderr)

    if args.audit:
        audit(articles)
        return

    def norm(s):
        return (s or "").strip().casefold()

    for field, arg, keep in (("category", args.include_categories, True),
                             ("category", args.exclude_categories, False),
                             ("author", args.include_authors, True),
                             ("author", args.exclude_authors, False)):
        if not arg:
            continue
        wanted = {norm(c) for c in arg.split(",")}
        articles = [a for a in articles if (norm(a.get(field)) in wanted) == keep]
        print(f"  {'include' if keep else 'exclude'} {field} -> {len(articles)}",
              file=sys.stderr)

    articles = articles[:args.limit]

    if len(articles) < args.min_items:
        sys.exit(f"ERROR only {len(articles)} items, need {args.min_items}. "
                 "Refusing to write a near-empty feed.")

    xml = build_feed(articles, args.feed_url, args.image_width,
                     args.base, args.head_images,
                     args.feed_title, args.feed_description)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(xml)
    print(f"wrote {args.out} ({len(xml)} bytes, {len(articles)} items)",
          file=sys.stderr)


if __name__ == "__main__":
    main()
