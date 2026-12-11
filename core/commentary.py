"""Written market commentary: one paragraph per market, rebuilt once per hour from Yahoo data + Google News headlines."""
from __future__ import annotations

import datetime as dt
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional

import streamlit as st

from core.market import fetch_headlines, fetch_market_snapshot

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/London")
except Exception:  # noqa: BLE001
    TZ = None


def now_local() -> dt.datetime:
    return dt.datetime.now(TZ) if TZ else dt.datetime.now()


def hour_key() -> str:
    """The latest full hour, e.g. '2026-11-26 14:00' — the commentary is rebuilt when this changes."""
    return now_local().replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def _esc(x: str) -> str:
    for ch in "\\*_[]$`":
        x = x.replace(ch, "\\" + ch)
    return x


def _when(d: Optional[dt.date], today: dt.date) -> str:
    if d is None or d >= today:
        return "today"
    if (today - d).days == 1:
        return "yesterday"
    return f"on {d:%A}"


def _verb(day: float, typical: float) -> str:
    """Describe a % move relative to what is normal for that market."""
    r = abs(day * 100) / typical
    if r < 0.25:
        return "were little changed"
    up = day > 0
    if r < 0.7:
        return "edged higher" if up else "edged lower"
    if r < 1.6:
        return "rose" if up else "fell"
    if r < 2.6:
        return "rallied strongly" if up else "sold off"
    return "surged" if up else "tumbled"


def _trend(day: float, mtd: Optional[float], typical: float) -> str:
    """Put today's move into the context of the month so far."""
    if mtd is None or abs(mtd * 100) < typical * 0.8:
        return "leaving them roughly flat for the month" if mtd is not None else ""
    m = f"{mtd * 100:+.1f}%"
    if abs(day * 100) < typical * 0.25:
        return f"keeping the month-to-date move at {m}"
    if (day > 0) == (mtd > 0):
        return f"extending the month's {'gain' if mtd > 0 else 'loss'} to {m}"
    return f"{'recovering part of' if day > 0 else 'giving back some of'} this month's {'losses' if mtd < 0 else 'gains'} ({m} MTD)"


def _news(queries: List[str], n: int = 2) -> str:
    """Up to n distinct headlines across the queries, as a markdown sentence with links."""
    seen, picks = set(), []
    from core.bg import pmap
    found = dict(zip(queries, pmap(lambda q: fetch_headlines(q, n=4), queries)))
    for q in queries:
        for h in found[q]:
            key = h["title"].lower()[:60]
            if key in seen or not h.get("title"):
                continue
            seen.add(key)
            picks.append(h)
            break
        if len(picks) >= n:
            break
    if not picks:
        return ""
    parts = [f"[{_esc(h['title'])}]({h['link']})" + (f" ({_esc(h['source'])})" if h.get("source") else "") for h in picks]
    return "  \n*In the news:* " + " · ".join(parts)


def _pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _equities(mk: Dict, today: dt.date) -> Optional[str]:
    s = []
    spx, ndx = mk.get("S&P 500"), mk.get("Nasdaq")
    if spx:
        when = _when(spx.get("date"), today)
        lead = ""
        if ndx:
            gap = (ndx["day"] - spx["day"]) * 100
            if abs(gap) >= 0.3:
                lead = f", with technology {'leading' if gap > 0 else 'lagging'} (Nasdaq {_pct(ndx['day'])})"
            else:
                lead = f" (Nasdaq {_pct(ndx['day'])})"
        closed = ""
        if when != "today":
            now = now_local()
            if now.weekday() >= 5:
                closed = " US markets are closed for the weekend."
            elif now.hour * 60 + now.minute >= 15 * 60:  # US cash open is 14:30 UK time
                closed = " US markets are closed today (holiday), so these are the latest closing levels."
            else:
                closed = " US markets have not opened yet today, so these are the latest closing levels."
        tr = _trend(spx["day"], spx.get("mtd"), 1.0)
        s.append(f"**US stocks {_verb(spx['day'], 1.0)} {when}**: the S&P 500 moved {_pct(spx['day'])} to "
                 f"{spx['last']:,.0f}{lead}" + (f", {tr}" if tr else "") + "." + closed)
    eu = [(n, mk[n]) for n in ("Euro Stoxx 50", "DAX", "FTSE 100") if n in mk]
    if eu:
        ref = eu[0][1]
        when = _when(ref.get("date"), today)
        names = ", ".join(f"{n} {_pct(d['day'])}" for n, d in eu)
        tr = _trend(ref["day"], ref.get("mtd"), 1.0)
        div = ""
        days = [d["day"] for _, d in eu]
        if max(days) > 0.002 and min(days) < -0.002:
            div = " Performance across countries was mixed."
        s.append(f"**European shares {_verb(ref['day'], 1.0)} {when}** ({names})" + (f", {tr}" if tr else "") + "." + div)
    nk = mk.get("Nikkei 225")
    if nk:
        s.append(f"In Tokyo the Nikkei {_verb(nk['day'], 1.3).replace('were', 'was')} {_when(nk.get('date'), today)} "
                 f"({_pct(nk['day'])}" + (f", {_pct(nk['mtd'])} MTD" if nk.get("mtd") is not None else "") + ").")
    if not s:
        return None
    return " ".join(s) + _news(["stock market today Wall Street", "European stocks close", "Nikkei Japan stocks"])


def _rates(mk: Dict, today: dt.date) -> Optional[str]:
    tnx, vix, spx = mk.get("US 10Y yield"), mk.get("VIX"), mk.get("S&P 500")
    s = []
    if tnx:
        bp = (tnx["last"] - tnx["prev"]) * 100
        bpm = (tnx["last"] - tnx["m0"]) * 100 if tnx.get("m0") else None
        mv = "were broadly unchanged" if abs(bp) < 2 else (f"{'rose' if bp > 0 else 'fell'} {abs(bp):.0f} bp")
        txt = f"**US Treasury yields {mv} {_when(tnx.get('date'), today)}**, with the 10-year at {tnx['last']:.2f}%"
        if bpm is not None and abs(bpm) >= 5:
            txt += f" ({bpm:+.0f} bp this month)"
        txt += "."
        if spx and abs(bp) >= 3 and abs(spx["day"]) >= 0.004:
            if bp > 0 and spx["day"] < 0:
                txt += " Higher yields alongside weaker stocks suggests investors are worried about rates staying high."
            elif bp < 0 and spx["day"] < 0:
                txt += " Falling yields as stocks slipped points to a move into safe-haven bonds."
            elif bp < 0 and spx["day"] > 0:
                txt += " Lower yields are giving equities some support."
            else:
                txt += " Rising yields with stronger stocks reads as optimism about growth."
        s.append(txt)
    if vix:
        lvl = vix["last"]
        mood = ("calm" if lvl < 15 else "normal" if lvl < 20 else "nervous" if lvl < 28 else "stressed")
        chg = vix["day"] * 100
        s.append(f"**Volatility**: the VIX is at {lvl:.1f}, a {mood} reading"
                 + (f", {'up' if chg > 0 else 'down'} {abs(chg):.0f}% " + ("on the day" if _when(vix.get("date"), today) == "today" else _when(vix.get("date"), today)) if abs(chg) >= 3 else "")
                 + ("; option protection is expensive" if lvl >= 25 else "") + ".")
    if not s:
        return None
    return " ".join(s) + _news(["Treasury yields Fed", "stock market volatility VIX"])


def _fx(mk: Dict, today: dt.date) -> Optional[str]:
    eu, gb = mk.get("EUR/USD"), mk.get("GBP/EUR")
    s = []
    if eu:
        d = eu["day"] * 100
        if abs(d) < 0.1:
            txt = f"**The euro was steady against the dollar** at {eu['last']:.4f}"
        else:
            txt = (f"**The dollar {'weakened' if d > 0 else 'strengthened'} against the euro**, "
                   f"with EUR/USD {'up' if d > 0 else 'down'} {abs(d):.1f}% at {eu['last']:.4f}")
        if eu.get("mtd") is not None and abs(eu["mtd"]) >= 0.005:
            txt += f" ({_pct(eu['mtd'])} this month)"
        if d >= 0.1:
            txt += "; for a euro-based investor that trims the value of dollar assets"
        elif d <= -0.1:
            txt += "; for a euro-based investor that lifts the value of dollar assets"
        s.append(txt + ".")
    if gb:
        d = gb["day"] * 100
        if abs(d) < 0.1:
            s.append(f"Sterling was flat at {gb['last']:.4f} euros.")
        else:
            s.append(f"Sterling {'gained' if d > 0 else 'lost'} {abs(d):.1f}% against the euro to {gb['last']:.4f}"
                     + (f" ({_pct(gb['mtd'])} MTD)" if gb.get("mtd") is not None else "") + ".")
    if not s:
        return None
    return " ".join(s) + _news(["EUR/USD euro dollar forex", "pound to euro sterling"])


def _commodities(mk: Dict, today: dt.date) -> Optional[str]:
    s = []
    g = mk.get("Gold")
    if g:
        tr = _trend(g["day"], g.get("mtd"), 1.2)
        s.append(f"**Gold {_verb(g['day'], 1.2).replace('were', 'was')}** ({_pct(g['day'])} to ${g['last']:,.0f}/oz)"
                 + (f", {tr}" if tr else "") + ".")
    oil = [(n, mk[n]) for n in ("Brent", "WTI crude") if n in mk]
    if oil:
        day = sorted(d["day"] for _, d in oil)[len(oil) // 2]
        names = " and ".join(f"{n} ${d['last']:,.1f} ({_pct(d['day'])})" for n, d in oil)
        spread = abs(oil[0][1]["day"] - oil[-1][1]["day"]) if len(oil) > 1 else 0
        note = " The gap between the two benchmarks partly reflects a futures contract roll." if spread > 0.02 else ""
        s.append(f"**Oil {_verb(day, 2.0)}**: {names}." + note)
    b = mk.get("Bitcoin")
    if b:
        tr = _trend(b["day"], b.get("mtd"), 3.0)
        s.append(f"**Bitcoin {_verb(b['day'], 3.0).replace('were', 'was')}** ({_pct(b['day'])} to ${b['last']:,.0f})"
                 + (f", {tr}" if tr else "") + ".")
    if not s:
        return None
    return " ".join(s) + _news(["oil prices", "gold price", "bitcoin price"])


def _big_picture(mk: Dict, today: dt.date) -> Optional[str]:
    """One-line read of overall risk appetite, from markets that have traded today."""
    live = {n: d for n, d in mk.items() if d.get("date") is None or d["date"] >= today}
    pts = []
    for n in ("S&P 500", "Euro Stoxx 50", "Nikkei 225"):
        if n in live:
            pts.append(1 if live[n]["day"] > 0.003 else -1 if live[n]["day"] < -0.003 else 0)
    if "VIX" in live:
        pts.append(-1 if live["VIX"]["day"] > 0.03 else 1 if live["VIX"]["day"] < -0.03 else 0)
    if not pts:
        return None
    sc = sum(pts)
    if sc >= 2:
        return "**Big picture: a risk-on session**: equities are firmer and volatility is easing."
    if sc <= -2:
        return "**Big picture: a risk-off session**: equities are under pressure and investors are seeking safety."
    return "**Big picture: a mixed session** without a clear direction across markets."


# ---------- "From the wires": market-wrap summaries from free news feeds ----------
WIRE_FEEDS = [  # (source, url) — public feeds: headline + standfirst; links open the full article (subscriptions apply)
    ("FT", "https://www.ft.com/markets?format=rss"),
    ("FT", "https://www.ft.com/global-economy?format=rss"),
    ("WSJ", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain"),
    ("WSJ", "https://feeds.content.dowjones.io/public/rss/socialeconomyfeed"),
    ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"),
    ("Bloomberg", "https://feeds.bloomberg.com/economics/news.rss"),
    ("CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362"),
    ("Investing.com", "https://www.investing.com/rss/news_25.rss"),
]
# words that mark a story as being about markets / the macro picture (weights)
MARKET_WORDS = {
    "stocks": 3, "shares": 3, "markets": 3, "market": 2, "equities": 3, "wall street": 3, "s&p": 3, "nasdaq": 3,
    "dow": 2, "ftse": 3, "dax": 3, "stoxx": 3, "nikkei": 3, "yields": 3, "treasur": 3, "bond": 2, "gilt": 3,
    "fed": 3, "ecb": 3, "bank of england": 3, "boj": 3, "central bank": 3, "rates": 2, "rate cut": 3, "rate hike": 3,
    "inflation": 3, "recession": 2, "economy": 2, "gdp": 2, "jobs": 1, "tariff": 2, "dollar": 2, "euro": 2,
    "sterling": 2, "pound": 2, "yen": 2, "oil": 2, "brent": 3, "gold": 2, "bitcoin": 2, "crypto": 2, "volatility": 2,
    "sell-off": 3, "selloff": 3, "rally": 3, "investors": 2, "earnings": 1,
}


@st.cache_data(ttl=1800, show_spinner=False)
def _feed(url: str) -> List[Dict]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        root = ET.fromstring(urllib.request.urlopen(req, timeout=15).read())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for it in root.iter("item"):
        import html as _html
        desc = re.sub(r"<[^>]+>", "", _html.unescape(it.findtext("description") or "")).strip()
        raw = it.findtext("pubDate") or ""
        try:
            when = parsedate_to_datetime(raw)
        except Exception:  # noqa: BLE001
            try:  # Investing.com uses "2026-11-26 17:53:29" (UTC)
                when = dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
            except Exception:  # noqa: BLE001
                when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        out.append({"title": (it.findtext("title") or "").strip(), "summary": desc,
                    "link": (it.findtext("link") or "").strip(), "when": when})
    return out


def _market_score(text: str) -> int:
    t = text.lower()
    return sum(w for k, w in MARKET_WORDS.items() if k in t)


_STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "as", "at", "by", "with", "is", "after", "its", "set", "new"}


def _words(t: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 2 and w not in _STOP}


@st.cache_data(ttl=3 * 3600, show_spinner=False, max_entries=6)
def wire_summaries(as_of_hour: str, n: int = 5, max_age_hours: int = 30, per_source: int = 2) -> List[Dict]:
    """The n most market-relevant recent stories across outlets: one per story, at most per_source per outlet."""
    now = dt.datetime.now(dt.timezone.utc)
    cands = []
    from core.bg import pmap
    feeds = pmap(lambda su: _feed(su[1]), WIRE_FEEDS)
    for (source, url), items in zip(WIRE_FEEDS, feeds):
        for it in items:
            if not it["title"] or not it["when"]:
                continue
            age_h = (now - it["when"]).total_seconds() / 3600
            if age_h > max_age_hours or age_h < -1:
                continue
            ts, ss = _market_score(it["title"]), _market_score(it["summary"])
            if ts + ss < 3:
                continue
            rank = 2 * ts + ss + (3 if it["summary"] else -3) - age_h / 3
            cands.append({**it, "source": source, "rank": rank, "words": _words(it["title"] + " " + it["summary"])})
    cands.sort(key=lambda c: c["rank"], reverse=True)
    picked, per = [], {}
    for c in cands:
        if per.get(c["source"], 0) >= per_source:
            continue
        if any(len(c["words"] & p["words"]) / max(1, min(len(c["words"]), len(p["words"]))) > 0.35 for p in picked):
            continue  # same story as one already picked
        picked.append(c)
        per[c["source"]] = per.get(c["source"], 0) + 1
        if len(picked) >= n:
            break
    for p_ in picked:
        p_.pop("words", None)
    return picked


def wires_markdown(items: List[Dict]) -> str:
    lines = []
    for it in items:
        when = it["when"].astimezone(TZ) if TZ else it["when"]
        line = f"- **[{_esc(it['title'])}]({it['link']})**"
        if it["summary"]:
            line += f" — {_esc(it['summary'])}"
        line += f" *({it['source']}, {when:%a %H:%M})*"
        lines.append(line)
    return "\n".join(lines)


# ---------- Claude-written version (used when an Anthropic API key is in Secrets) ----------
CLAUDE_MODEL = "claude-opus-5-5"
NEWS_QUERIES = ["stock market today", "Wall Street stocks", "European stocks", "Nikkei Japan stocks",
                "Treasury yields Federal Reserve", "ECB interest rates", "euro dollar forex", "pound sterling",
                "oil prices", "gold price", "bitcoin price", "global economy markets"]

SYSTEM_PROMPT = """You write the market commentary box on a private investor's portfolio dashboard. \
The investor is based in Europe and reports in euros. You receive market data and recent news headlines.

Write exactly five short paragraphs, separated by blank lines, each starting with a bold lead-in: \
**Big picture**, **Equities**, **Rates & volatility**, **Currencies**, **Commodities & crypto**. \
Two to four sentences each, about 250 words in total. Plain, confident English, like a good private-bank morning note.

Rules:
- Explain what is moving and why. Use the headlines for the why, and cite the ones you rely on with their \
number in square brackets, e.g. [3]. Only state a cause if a headline supports it; otherwise describe the move without inventing a reason.
- Ignore headlines that are stale or contradict the data (for example a "stocks fall" headline on a day the data shows a rise).
- Each instrument has the date of its latest data. If that date is before today, that market has not traded today \
(closed, holiday or not yet open): say so and describe its last session in the past tense.
- Quote levels and moves from the data; do not make up numbers.
- Where relevant, note what a move means for a euro-based investor (for example a weaker dollar lowers the euro value of US assets).
- No investment advice, no recommendations, no headings beyond the bold lead-ins, no bullet points, no preamble."""


def _api_key() -> Optional[str]:
    try:
        k = st.secrets.get("anthropic_api_key")
    except Exception:  # noqa: BLE001  (no secrets file locally)
        k = None
    return k or os.environ.get("ANTHROPIC_API_KEY")


def claude_enabled() -> bool:
    return bool(_api_key())


@st.cache_data(ttl=3600, show_spinner=False)
def _news_items(query: str, n: int = 4) -> List[Dict]:
    """Recent headlines with publication time, from Google News RSS (past 2 days)."""
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(query + " when:2d")
           + "&hl=en-GB&gl=GB&ceid=GB:en")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        root = ET.fromstring(urllib.request.urlopen(req, timeout=15).read())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for it in root.iter("item"):
        title, src = it.findtext("title") or "", it.findtext("source") or ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "")
            when = when.astimezone(TZ) if TZ else when
        except Exception:  # noqa: BLE001
            when = None
        out.append({"title": title, "source": src, "link": it.findtext("link"), "when": when})
        if len(out) >= n:
            break
    return out


def _facts(mk: Dict, now: dt.datetime) -> str:
    lines = [f"Now: {now:%A %d %B %Y, %H:%M} UK time (today = {now:%Y-%m-%d})", "",
             "Instrument | latest | day change | month to date | latest data date"]
    for name, d in mk.items():
        if name == "US 10Y yield":
            bp = (d["last"] - d["prev"]) * 100
            mtd = f"{(d['last'] - d['m0']) * 100:+.0f} bp" if d.get("m0") else "n/a"
            lines.append(f"{name} | {d['last']:.2f}% | {bp:+.0f} bp | {mtd} | {d.get('date')}")
        else:
            mtd = f"{d['mtd'] * 100:+.2f}%" if d.get("mtd") is not None else "n/a"
            lines.append(f"{name} | {d['last']:,.4g} | {d['day'] * 100:+.2f}% | {mtd} | {d.get('date')}")
    return "\n".join(lines)


def _collect_news() -> List[Dict]:
    seen, items = set(), []
    for q in NEWS_QUERIES:
        for h in _news_items(q):
            key = h["title"].lower()[:70]
            if key and key not in seen:
                seen.add(key)
                items.append(h)
    items.sort(key=lambda h: h["when"] or dt.datetime.min.replace(tzinfo=TZ), reverse=True)
    return items[:30]


def _link_citations(text: str, news: List[Dict]) -> str:
    """Turn [3] / [3, 7] markers into links to the cited articles."""
    def repl(m):
        links = []
        for i in re.findall(r"\d+", m.group(0)):
            k = int(i) - 1
            if 0 <= k < len(news):
                links.append(f"[{_esc(news[k]['source'] or 'source')}]({news[k]['link']})")
        return f"({', '.join(links)})" if links else ""
    text = text.replace("$", "\\$")
    return re.sub(r"\[\d+(?:\s*,\s*\d+)*\]", repl, text)


@st.cache_data(ttl=3 * 3600, show_spinner=False, max_entries=6)
def claude_narrative(as_of_hour: str) -> List[str]:
    """Market commentary written by Claude from market data and headlines. Raises on failure (failures aren't cached).
    Only market data and public headlines are sent: no holdings or amounts."""
    import anthropic

    mk = fetch_market_snapshot()
    if not mk:
        raise RuntimeError("no market data")
    news = _collect_news()
    heads = "\n".join(f"[{i}] {h['title']} ({h['source']}, {h['when']:%a %d %b %H:%M})" if h["when"]
                      else f"[{i}] {h['title']} ({h['source']})" for i, h in enumerate(news, 1))
    user = f"{_facts(mk, now_local())}\n\nRecent headlines:\n{heads or '(none available)'}"
    client = anthropic.Anthropic(api_key=_api_key(), timeout=90.0)
    resp = client.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16000,
        output_config={"effort": "medium"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined the request")
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    if not text:
        raise RuntimeError("empty response")
    return [_link_citations(p.strip(), news) for p in re.split(r"\n\s*\n", text) if p.strip()]


def written_commentary(as_of_hour: str):
    """(paragraphs, source, error): Claude's version when a key is set, else (or on failure) the rule-based one."""
    err = None
    if claude_enabled():
        try:
            return claude_narrative(as_of_hour), "claude", None
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:200]}"
    return market_narrative(as_of_hour), "rules", err


@st.cache_data(ttl=3 * 3600, show_spinner=False, max_entries=6)
def market_narrative(as_of_hour: str) -> List[str]:
    """Paragraphs describing what is happening in markets. Cached per hour, so it refreshes at each full hour."""
    mk = fetch_market_snapshot()
    if not mk:
        return []
    today = now_local().date()
    paras = [p for p in (_big_picture(mk, today), _equities(mk, today), _rates(mk, today),
                         _fx(mk, today), _commodities(mk, today)) if p]
    return paras
