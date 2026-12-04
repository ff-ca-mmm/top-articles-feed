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

Modes:
  scrape (default)      - live fetch; needs outbound egress to the site
  --audit               - scrape, then PRINT what was found per article and
                          exit without writing a feed. Run this first.
  --from-seed FILE      - build from a captured JSON snapshot; no network

Usage:
  python3 mm_rss.py --audit
  python3 mm_rss.py --out rss.xml
  python3 mm_rss.py --exclude-authors Reuters --out house.xml
"""

import argparse
import html
import json
import re
import sys
import urllib.parse
from datetime import datetime, timedelta
from email.utils import format_datetime
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

BASE = "https://modemarketmunchies.com"
TZ = ZoneInfo("America/New_York")

# Market Munchies is Mode's own property, but it sits behind a WAF that looks
# like it refuses clients identifying themselves as scripts. These are ordinary
# browser headers. Override with --user-agent if the block changes shape.
# robots.txt disallows /api/ - we only ever request the homepage and
# /articles/* pages, both of which are permitted.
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

# Articles carry only a date, never a clock time. To keep same-day items in a
# stable, correct order we anchor them at this hour and step backwards a minute
# per position, so homepage order survives into the feed.
ANCHOR_HOUR = 12

MIDDOT = "·"

# "Reuters·Dec 2, 2026·1 min read" / "Market Munchies·Dec 2, 2026·5 min read"
DATE_RE = re.compile(
    r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\s*" + MIDDOT + r"\s*(\d+)\s*min read")
IMG_RE = re.compile(r"/_next/image\?url=(%2Fapi%2Fmedia%2Ffile%2F[^&\"'\s<>]+)")
# Many media filenames embed their native size, e.g. "Dec 2 hero-1600x900.png"
# or "300x300-560.300x300". Used to avoid upscaling small source art.
NATIVE_SIZE_RE = re.compile(r"(\d{3,4})x(\d{3,4})")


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


# ---------------------------------------------------------------- scraping

class Blocked(RuntimeError):
    """The site refused this client outright, rather than erroring."""


def _get(url, timeout=25):
    import requests
    r = requests.get(url, headers=HEADERS, timeout=timeout)
    if r.status_code in (401, 403, 406, 429, 503):
        raise Blocked(
            f"HTTP {r.status_code} from {url}\n"
            f"  The site refused this client rather than failing.\n"
            f"  User-Agent sent: {HEADERS['User-Agent'][:70]}\n"
            f"  First 200 chars of response: {r.text[:200]!r}\n"
            f"  403/406 usually means the WAF rejected the client's identity;\n"
            f"  429 means rate limiting; 503 often means a challenge page.\n"
            f"  Try --user-agent, or move the job somewhere with a different\n"
            f"  network path. See README caveat 2.")
    r.raise_for_status()
    return r.text


def list_article_slugs(base=BASE, limit=25):
    """Homepage, in order, newest first. Dedupes but preserves order."""
    doc = _get(base + "/")
    slugs, seen = [], set()
    for m in re.finditer(r'href="(/articles/[A-Za-z0-9\-_]+)"', doc):
        slug = m.group(1)
        if slug not in seen:
            seen.add(slug)
            slugs.append(slug)
    return slugs[:limit]


def parse_article(doc, path):
    """Extract one article's fields from its server-rendered HTML.

    Structure as observed 2026-12-03:
        <category>
        <h1>
        <dek / standfirst>
        <byline>·<Mon D, YYYY>·<N> min read
        ... body ...
    The byline is "Reuters" on wire items and "Market Munchies" (or a person's
    name) on house items, which is the only reliable way to tell them apart.
    """
    out = {"slug": path.rsplit("/", 1)[-1]}
    lines = page_text(doc)
    blob = "\n".join(lines)

    m = re.search(r"<h1[^>]*>(.*?)</h1>", doc, re.S | re.I)
    out["title"] = _strip_tags(m.group(1)) if m else ""

    # Date + read time, then walk backwards for the byline.
    out["date"], out["minutes"], out["author"] = "", None, ""
    dm = DATE_RE.search(blob)
    if dm:
        out["date"] = dm.group(1)
        out["minutes"] = int(dm.group(2))
        before = blob[:dm.start()].rstrip().rstrip(MIDDOT).rstrip()
        if before:
            cand = before.splitlines()[-1].strip().rstrip(MIDDOT).strip()
            # A byline is short; anything long is the dek bleeding in.
            if 0 < len(cand) <= 60:
                out["author"] = cand

    # Category sits on the line directly above the h1.
    out["category"] = ""
    if out["title"]:
        for i, l in enumerate(lines):
            if l == out["title"] and i > 0:
                prev = lines[i - 1].strip()
                if 0 < len(prev) <= 40 and not DATE_RE.search(prev):
                    out["category"] = prev
                break

    # Featured image. Skip upscaling art that is natively smaller.
    im = IMG_RE.search(html.unescape(doc))
    out["image"] = im.group(1) if im else None
    out["native_width"] = None
    if out["image"]:
        name = urllib.parse.unquote(urllib.parse.unquote(out["image"]))
        sm = NATIVE_SIZE_RE.search(name)
        if sm:
            out["native_width"] = int(sm.group(1))

    # Description: the dek (== meta description) beats a raw first paragraph.
    out["excerpt"] = meta_description(doc)
    if not out["excerpt"]:
        for p in re.findall(r"<p[^>]*>(.*?)</p>", doc, re.S | re.I):
            text = _strip_tags(p)
            if len(text) > 80:
                out["excerpt"] = text
                break
    return out


def scrape(base=BASE, limit=25):
    articles = []
    for path in list_article_slugs(base, limit):
        try:
            articles.append(parse_article(_get(base + path), path))
        except Exception as e:  # one bad article must not kill the run
            print(f"  ! skipped {path}: {e}", file=sys.stderr)
    return articles


def image_bytes(url):
    """HEAD the image for enclosure/@length. 0 if unknown (widely tolerated)."""
    try:
        import requests
        r = requests.head(url, headers=HEADERS, timeout=15, allow_redirects=True)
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
               feed_description="Markets, business and insider-trading coverage "
                                "from Market Munchies."):
    now = datetime.now(TZ)

    per_date_seen = {}
    items = []
    for art in articles:
        if not art.get("date") or not art.get("title"):
            continue
        n = per_date_seen.get(art["date"], 0)
        per_date_seen[art["date"]] = n + 1
        art = dict(art)
        art["_pubdate"] = pubdate_for(art["date"], n)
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
        img = image_url(art.get("image"), image_width, base=base,
                        native_width=art.get("native_width"))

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
                         f'length="{length}" type="image/png"/>')
            parts.append(f'<media:content url={quoteattr(img)} '
                         'medium="image" type="image/png"/>')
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
    """Print what the scraper actually found, so a first run diagnoses the site
    instead of silently emitting a broken feed."""
    print(f"\n{len(articles)} articles\n")
    hdr = f"{'byline':<20} {'category':<18} {'date':<14} {'img':<4} {'desc':<5} slug"
    print(hdr)
    print("-" * len(hdr))
    for a in articles:
        print(f"{(a.get('author') or '-'):<20} "
              f"{(a.get('category') or '-'):<18} "
              f"{(a.get('date') or '-'):<14} "
              f"{('yes' if a.get('image') else 'NO'):<4} "
              f"{(str(len(a.get('excerpt') or '')) ):<5} "
              f"{a.get('slug')}")
    from collections import Counter
    print("\nbylines:   ", dict(Counter(a.get("author") or "-" for a in articles)))
    print("categories:", dict(Counter(a.get("category") or "-" for a in articles)))
    missing = [a["slug"] for a in articles if not a.get("image")]
    if missing:
        print(f"\nWARNING {len(missing)} articles with no image:")
        for s in missing:
            print("  ", s)
    nodate = [a["slug"] for a in articles if not a.get("date")]
    if nodate:
        print(f"\nWARNING {len(nodate)} articles with no date (dropped from feed):")
        for s in nodate:
            print("  ", s)


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="rss.xml")
    ap.add_argument("--from-seed", dest="seed")
    ap.add_argument("--audit", action="store_true",
                    help="print what was scraped and exit; writes no feed")
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--image-width", type=int, default=1200)
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--feed-url", default=(
        "https://ff-ca-mmm.github.io/top-articles-feed/market-munchies-rss.xml"))
    ap.add_argument("--head-images", action="store_true",
                    help="HEAD each image to fill enclosure/@length (slower)")
    ap.add_argument("--include-categories")
    ap.add_argument("--exclude-categories")
    ap.add_argument("--include-authors")
    ap.add_argument("--exclude-authors",
                    help='e.g. "Reuters" to drop licensed wire items')
    ap.add_argument("--feed-title", default="Market Munchies")
    ap.add_argument("--feed-description",
                    default="Markets, business and insider-trading coverage "
                            "from Market Munchies.")
    ap.add_argument("--min-items", type=int, default=1,
                    help="fail if fewer than this many items survive filtering")
    ap.add_argument("--user-agent", help="override the User-Agent header")
    args = ap.parse_args()

    if args.user_agent:
        HEADERS["User-Agent"] = args.user_agent

    if args.seed:
        with open(args.seed) as f:
            articles = json.load(f)["articles"]
        print(f"seed: {len(articles)} articles", file=sys.stderr)
    else:
        try:
            articles = scrape(args.base, args.limit)
        except Blocked as e:
            sys.exit(f"\nBLOCKED BY THE SITE\n{e}\n")
        except Exception as e:
            sys.exit(f"\nFETCH FAILED: {type(e).__name__}: {e}\n")
        print(f"scraped: {len(articles)} articles", file=sys.stderr)
        if not articles:
            sys.exit("ERROR reached the site but found no articles - the "
                     "homepage markup for /articles/ links has probably "
                     "changed. Run with --audit against a saved page.")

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
        articles = [a for a in articles
                    if (norm(a.get(field)) in wanted) == keep]
        print(f"  {'include' if keep else 'exclude'} {field} -> "
              f"{len(articles)}", file=sys.stderr)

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
