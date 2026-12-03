#!/usr/bin/env python3
"""
Parser tests for mm_rss.py.

The cloud container has no egress to modemarketmunchies.com, so scrape() can't
be exercised live. These fixtures reproduce the exact on-page text captured
from two real article pages on 2026-12-03 - one Reuters wire item, one house
item - so the extraction logic is at least proven against representative
markup before it runs anywhere.
"""
import sys
import feedparser
import mm_rss

# --- Fixture A: Reuters wire item ------------------------------------------
# Byline "Reuters", category "Market News", square 300x300 source art.
# The <script> carries a decoy date to prove script-stripping works.
FIXTURE_A = '''<html><head>
<title>US private payrolls increase moderately in November, ADP says — Market Munchies</title>
<meta name="viewport" content="width=device-width"/>
<meta name="description" content="US private payrolls increased moderately in November, the ADP National Employment Report showed on Wednesday."/>
</head><body>
<nav><a href="/">Home</a><a href="/category/analysis">Analysis</a></nav>
<span>Market News</span>
<h1>US private payrolls increase moderately in November, ADP says</h1>
<p>ADP says US private employers added 76,000 jobs in November, a touch below the 80,000 economists expected and up from a downwardly revised 67,000 in October.</p>
<div><strong>Reuters</strong>·Dec 2, 2026·1 min read</div>
<img src="/_next/image?url=%2Fapi%2Fmedia%2Ffile%2F300x300-560.300x300&amp;w=3840&amp;q=75" alt="US private payrolls increase moderately in November, ADP says"/>
<p>WASHINGTON - US private payrolls increased moderately in November, the ADP National Employment Report showed on Wednesday.</p>
<p><em>(Reporting by Lucia Mutikani, Editing by Chizu Nomiyama)</em></p>
<p><em>(c) Copyright Thomson Reuters 2026</em></p>
<script>window.__NEXT_DATA__={"decoy":"Jan 9, 2099·99 min read"}</script>
</body></html>'''

# --- Fixture B: house-written item -----------------------------------------
# Byline "Market Munchies", category "Deep Dive", 1600x900 hero with the
# double-encoded spaces (%2520) that the optimizer uses.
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
        print(f"PASS  {label:<42} {got!r}")
    else:
        print(f"FAIL  {label:<42} got {got!r}  want {want!r}")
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
wire = [x for x in arts if (x.get("author") or "").casefold() == "reuters"]
check("excluding Reuters leaves 1", len(house), 1)
check("  and it is the house item", house[0]["author"], "Market Munchies")
check("Reuters-only leaves 1", len(wire), 1)

print("\n--- Feed builds and parses ---")
xml = mm_rss.build_feed(arts, "https://example.com/f.xml")
d = feedparser.parse(xml)
check("bozo", d.bozo, False)
check("entries", len(d.entries), 2)
check("dc:creator survives", sorted(e.author for e in d.entries),
      ["Market Munchies", "Reuters"])
check("no same-day pubDate collision",
      len({e.published for e in d.entries}), 2)
check("enclosure present on both",
      sum(1 for e in d.entries if e.get("enclosures")), 2)

print()
if fails:
    print(f"FAILURES ({len(fails)}): {fails}")
    sys.exit(1)
print("All parser checks passed.")
