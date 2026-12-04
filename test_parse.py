#!/usr/bin/env python3
"""
Parser and refresh-logic tests for mm_rss.py.

No network. The fixtures reproduce the exact on-page text captured from two
real article pages on 2026-12-03 - one Reuters wire item, one house item - so
the extraction logic is proven against representative markup. The later
sections cover the rate-limit handling and the reuse path, which are what keep
the live job under the site's 429 limit.
"""
import sys
import time
import feedparser
import mm_rss

# --- Fixture A: Reuters wire item ------------------------------------------
FIXTURE_A = '''<html><head>
<title>US private payrolls increase moderately in November, ADP says — Market Munchies</title>
<meta name="description" content="US private payrolls increased moderately in November, the ADP National Employment Report showed on Wednesday."/>
</head><body>
<nav><a href="/">Home</a><a href="/category/analysis">Analysis</a></nav>
<span>Market News</span>
<h1>US private payrolls increase moderately in November, ADP says</h1>
<p>ADP says US private employers added 76,000 jobs in November, a touch below the 80,000 economists expected.</p>
<div><strong>Reuters</strong>·Dec 2, 2026·1 min read</div>
<img src="/_next/image?url=%2Fapi%2Fmedia%2Ffile%2F300x300-560.300x300&amp;w=3840&amp;q=75" alt="x"/>
<p>WASHINGTON - US private payrolls increased moderately in November, the ADP National Employment Report showed on Wednesday.</p>
<p><em>(c) Copyright Thomson Reuters 2026</em></p>
<script>window.__NEXT_DATA__={"decoy":"Jan 9, 2099·99 min read"}</script>
</body></html>'''

# --- Fixture B: house-written item -----------------------------------------
FIXTURE_B = '''<html><head>
<title>Sandisk's Stock Is Down About 70%. Its Profits Are Breaking Records. — Market Munchies</title>
<meta name="description" content="The memory chip giant trades at just three times projected annual earnings as its shares resume their slide."/>
</head><body>
<nav><a href="/">Home</a></nav>
<span>Deep Dive</span>
<h1>Sandisk&#39;s Stock Is Down About 70%. Its Profits Are Breaking Records.</h1>
<p>The memory chip giant trades at just three times projected annual earnings as its shares resume their slide.</p>
<div><strong>Market Munchies</strong>·Dec 2, 2026·5 min read</div>
<img src="/_next/image?url=%2Fapi%2Fmedia%2Ffile%2FDec%25202%2520hero-1600x900.png&amp;w=3840&amp;q=75"/>
<p>Sandisk (Nasdaq: SNDK) is making more money than ever, yet its stock has lost roughly 70% of its peak value.</p>
</body></html>'''

fails = []


def check(label, got, want):
    if got == want:
        print(f"PASS  {label:<44} {got!r}")
    else:
        print(f"FAIL  {label:<44} got {got!r}  want {want!r}")
        fails.append(label)


a = mm_rss.parse_article(FIXTURE_A, "/articles/us-private-payrolls")
b = mm_rss.parse_article(FIXTURE_B, "/articles/sandisks-stock")

print("--- Fixture A (Reuters wire) ---")
check("A title", a["title"], "US private payrolls increase moderately in November, ADP says")
check("A byline", a["author"], "Reuters")
check("A category", a["category"], "Market News")
check("A date", a["date"], "Dec 2, 2026")
check("A minutes", a["minutes"], 1)
check("A image", a["image"], "%2Fapi%2Fmedia%2Ffile%2F300x300-560.300x300")
check("A native width", a["native_width"], 300)
check("A excerpt is the dek/meta", a["excerpt"].startswith("US private payrolls increased"), True)

print("\n--- Fixture B (house) ---")
check("B title", b["title"], "Sandisk's Stock Is Down About 70%. Its Profits Are Breaking Records.")
check("B byline", b["author"], "Market Munchies")
check("B category", b["category"], "Deep Dive")
check("B date", b["date"], "Dec 2, 2026")
check("B minutes", b["minutes"], 5)
check("B native width", b["native_width"], 1600)
check("B keeps %2520 double-encoding", "%2520" in b["image"], True)

print("\n--- Image width never upscales ---")
ua = mm_rss.image_url(a["image"], 1200, native_width=a["native_width"])
ub = mm_rss.image_url(b["image"], 1200, native_width=b["native_width"])
check("A 300x300 source capped at w=300", ua.endswith("&w=300&q=75"), True)
check("B 1600x900 source served at w=1200", ub.endswith("&w=1200&q=75"), True)

print("\n--- Byline filtering (the Reuters question) ---")
arts = [a, b]
house = [x for x in arts if (x.get("author") or "").casefold() != "reuters"]
check("excluding Reuters leaves 1", len(house), 1)
check("  and it is the house item", house[0]["author"], "Market Munchies")

print("\n--- Feed builds and parses ---")
xml = mm_rss.build_feed(arts, "https://example.com/f.xml")
d = feedparser.parse(xml)
check("bozo", d.bozo, False)
check("entries", len(d.entries), 2)
check("dc:creator survives", sorted(e.author for e in d.entries),
      ["Market Munchies", "Reuters"])
check("no same-day pubDate collision", len({e.published for e in d.entries}), 2)
check("enclosure present on both",
      sum(1 for e in d.entries if e.get("enclosures")), 2)

# --- Rate limiting ---------------------------------------------------------
# The live failure was HTTP 429. A 429 must be retried with backoff, not
# treated as fatal on the first try, and Retry-After must be honoured.
print("\n--- 429 handling ---")


class FakeResp:
    def __init__(self, status, text="<html>ok</html>", retry_after=None):
        self.status_code = status
        self.text = text
        self.headers = {"Retry-After": retry_after} if retry_after else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = responses, 0
        self.headers = {}

    def get(self, url, **kw):
        r = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return r


slept = []
mm_rss.time.sleep = lambda s: slept.append(s)   # don't actually wait
mm_rss.DELAY = 0

mm_rss._SESSION = FakeSession([FakeResp(429, retry_after="7"), FakeResp(200)])
body = mm_rss._get("https://modemarketmunchies.com/")
check("429 then 200 succeeds", body, "<html>ok</html>")
check("  took 2 requests", mm_rss._SESSION.calls, 2)
check("  honoured Retry-After: 7", 7.0 in slept, True)

mm_rss._SESSION = FakeSession([FakeResp(429)])
try:
    mm_rss._get("https://modemarketmunchies.com/", max_retries=2)
    check("persistent 429 raises Blocked", False, True)
except mm_rss.Blocked as e:
    check("persistent 429 raises Blocked", True, True)
    check("  message says a new UA won't help", "not help" in str(e), True)

mm_rss._SESSION = FakeSession([FakeResp(403, text="denied")])
try:
    mm_rss._get("https://modemarketmunchies.com/")
    check("403 raises Blocked", False, True)
except mm_rss.Blocked:
    check("403 raises Blocked", True, True)

# --- Reuse path ------------------------------------------------------------
# The main defence against the rate limit: articles already in the published
# feed must round-trip out of it without being refetched, and must keep their
# original timestamps so subscribers don't see them resurface.
print("\n--- Reuse round-trip ---")
import tempfile, os
tmp = os.path.join(tempfile.mkdtemp(), "feed.xml")
with open(tmp, "w", encoding="utf-8") as f:
    f.write(xml)

known = mm_rss.load_existing(tmp)
check("recovered both articles", len(known), 2)
key = "https://modemarketmunchies.com/articles/sandisks-stock"
check("keyed by article URL", key in known, True)
r = known[key]
check("  title round-trips", r["title"], b["title"])
check("  byline round-trips", r["author"], "Market Munchies")
check("  category round-trips", r["category"], "Deep Dive")
check("  excerpt round-trips", r["excerpt"], b["excerpt"])
check("  image path round-trips", r["image"], b["image"])
check("  native width recomputed", r["native_width"], 1600)

rebuilt = mm_rss.build_feed(list(known.values()), "https://example.com/f.xml")
d2 = feedparser.parse(rebuilt)
check("rebuild parses", d2.bozo, False)
check("pubDates are STABLE across rebuild",
      sorted(e.published for e in d2.entries),
      sorted(e.published for e in d.entries))
check("guids are stable", sorted(e.id for e in d2.entries),
      sorted(e.id for e in d.entries))

print()
if fails:
    print(f"FAILURES ({len(fails)}): {fails}")
    sys.exit(1)
print("All checks passed.")
