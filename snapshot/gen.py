"""BBNB News static snapshot generator.

Calls a running bbnb backend (BASE, default http://127.0.0.1:8001) for every read-only GET the public site
needs and writes the answers as files into OUT (default ./out):
  k/<sha1(canonical key)[:24]>.json   JSON body of one GET (status 200 only)
  b/intro/<lang>/<gender>.mp3         anchor intro sounds
  b/card.jpg                          plain BBNB picture card (used for stories without a publisher photo)
  x/<sha1(lang|link)[:24]>.json       {"expanded_content","title"} for stories whose full text the backend prepared
  index.json                          {"generated": iso, "keys": {canonical: file}, "stats": {...}}
The Cloudflare Worker (worker/worker.mjs) computes the same canonical key, so both sides must agree:
  canonical = path + "?" + "&".join(sorted("k=v") for params not in IGNORE), values URL-decoded.
"""
import asyncio, hashlib, io, json, os, sys, time, urllib.parse
from datetime import datetime, timezone
import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8001").rstrip("/")
OUT = os.environ.get("OUT", "out")
CONC = int(os.environ.get("CONC", "8"))
IGNORE = {"v", "prepare", "limit", "_", "t"}
ORIGIN_MARK = "__BBNB_API__"

# State -> its own language (frontend statesConfig.js); Indian states/UTs only
STATES = {"AP": "te", "TS": "te", "TN": "ta", "KA": "kn", "KL": "ml", "DL": "hi", "UP": "hi", "RJ": "hi", "HR": "hi",
          "PB": "pa", "HP": "hi", "UK": "hi", "JK": "ur", "LA": "hi", "MH": "mr", "GJ": "gu", "GA": "hi", "WB": "bn",
          "BR": "hi", "JH": "hi", "OD": "od", "MP": "hi", "CG": "hi", "AS": "as", "AR": "hi", "MN": "hi", "ML": "hi",
          "MZ": "hi", "NL": "hi", "SK": "hi", "TR": "bn", "AN": "hi", "CH": "hi", "DN": "hi", "DD": "gu", "LD": "ml",
          "PY": "ta"}
LANGS = os.environ.get("LANGS", "en,hi,te,ta,kn,ml,mr,bn,gu,pa,od,as,ur").split(",")


def canonical(path_qs: str) -> str:
    u = urllib.parse.urlsplit(path_qs)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k not in IGNORE and v != ""]
    parts = sorted(f"{k}={v}" for k, v in q)
    return u.path + ("?" + "&".join(parts) if parts else "")


def fname(key: str) -> str:
    return "k/" + hashlib.sha1(key.encode()).hexdigest()[:24] + ".json"


def jobs():
    j = ["/api/ads/active?limit=3", "/api/deeksha/rooms", "/api/live/youtube", "/api/youtube/channel",
         "/api/streams/active", "/api/live/streams", "/api/news/hero-mix?limit=40", "/api/news/breaking",
         "/api/news/international", "/api/news/national", "/api/news/categories", "/api/features",
         "/api/newsroom/team", "/api/widget/headlines", "/api/news/featured", "/api/teachings/today"]
    for L in LANGS:
        j += [f"/api/news/breaking?language={L}", f"/api/news/editors-picks?language={L}",
              f"/api/news/featured?language={L}", f"/api/news/international?limit=20&language={L}",
              f"/api/news/national?limit=20&language={L}", f"/api/news?category=india&language={L}&limit=40",
              f"/api/news?language={L}&limit=40", f"/api/teachings/today?language={L}",
              f"/api/news/playlist?kind=article&language={L}&category=india&limit=15&prepare=0"]
    # 2026-12-24 (owner: category pages showed state news in snapshot mode): each topic page's own list (English;
    # the Worker falls back to it for other languages and for ?location=)
    for C in ("politics", "business", "technology", "entertainment", "sports", "science", "health", "world"):
        j += [f"/api/news?category={C}&language=en&limit=40"]
    for S, nat in STATES.items():
        for L in dict.fromkeys([nat, "en"]):
            j += [f"/api/news?location={S}&language={L}&limit=40",
                  f"/api/news/playlist?kind=article&language={L}&location={S}&limit=20&prepare=0"]
        j += [f"/api/news/live-radio/{S}?limit=15",
              f"/api/news/playlist?kind=bulletin&language={nat}&location={S}&limit=15&prepare=0"]
    return j


# 2026-12-29 (owner: when another country is picked, the slides must show that country's own states/regions,
# in its own language, only fresh news). Google News regional search per region -> hero/<CC>.json
HERO_REGIONS = json.loads('{"US": {"lang": "en", "hl": "en-US", "ceid": "US:en", "regions": [["CA", "California"], ["TX", "Texas"], ["NY", "New York"], ["FL", "Florida"], ["IL", "Illinois"], ["PA", "Pennsylvania"], ["OH", "Ohio"], ["GA", "Georgia state"], ["WA", "Washington state"], ["MI", "Michigan"]]}, "GB": {"lang": "en", "hl": "en-GB", "ceid": "GB:en", "regions": [["ENG", "England"], ["SCT", "Scotland"], ["WLS", "Wales"], ["NIR", "Northern Ireland"], ["LDN", "London"], ["MAN", "Manchester"], ["BIR", "Birmingham"]]}, "CA": {"lang": "en", "hl": "en-CA", "ceid": "CA:en", "regions": [["ON", "Ontario"], ["QC", "Quebec"], ["BC", "British Columbia"], ["AB", "Alberta"], ["MB", "Manitoba"], ["SK", "Saskatchewan"], ["NS", "Nova Scotia"]]}, "AU": {"lang": "en", "hl": "en-AU", "ceid": "AU:en", "regions": [["NSW", "New South Wales"], ["VIC", "Victoria"], ["QLD", "Queensland"], ["WA", "Western Australia"], ["SA", "South Australia"], ["TAS", "Tasmania"], ["ACT", "Canberra"]]}, "DE": {"lang": "de", "hl": "de", "ceid": "DE:de", "regions": [["BY", "Bayern"], ["BE", "Berlin"], ["NW", "Nordrhein-Westfalen"], ["BW", "Baden-W├╝rttemberg"], ["HH", "Hamburg"], ["HE", "Hessen"], ["NI", "Niedersachsen"], ["SN", "Sachsen"]]}, "FR": {"lang": "fr", "hl": "fr", "ceid": "FR:fr", "regions": [["IDF", "├Äle-de-France"], ["ARA", "Auvergne-Rh├┤ne-Alpes"], ["PAC", "Provence-Alpes-C├┤te d\'Azur"], ["OCC", "Occitanie"], ["NAQ", "Nouvelle-Aquitaine"], ["HDF", "Hauts-de-France"], ["BRE", "Bretagne"], ["GES", "Grand Est"]]}, "JP": {"lang": "ja", "hl": "ja", "ceid": "JP:ja", "regions": [["13", "µ¥▒Σ║¼"], ["27", "σñºΘÿ¬"], ["14", "τÑ₧σÑêσ╖¥"], ["23", "µä¢τƒÑ"], ["01", "σîùµ╡╖Θüô"], ["40", "τªÅσ▓í"], ["26", "Σ║¼Θâ╜"]]}, "CN": {"lang": "zh", "hl": "zh-CN", "ceid": "CN:zh-Hans", "regions": [["BJ", "σîùΣ║¼"], ["SH", "Σ╕èµ╡╖"], ["GD", "σ╣┐Σ╕£"], ["ZJ", "µ╡Öµ▒ƒ"], ["JS", "µ▒ƒΦïÅ"], ["SC", "σ¢¢σ╖¥"], ["HB", "µ╣ûσîù"]]}, "RU": {"lang": "ru", "hl": "ru", "ceid": "RU:ru", "regions": [["MOW", "╨£╨╛╤ü╨║╨▓╨░"], ["SPE", "╨í╨░╨╜╨║╤é-╨ƒ╨╡╤é╨╡╤Ç╨▒╤â╤Ç╨│"], ["KDA", "╨Ü╤Ç╨░╤ü╨╜╨╛╨┤╨░╤Ç╤ü╨║╨╕╨╣ ╨║╤Ç╨░╨╣"], ["SVE", "╨í╨▓╨╡╤Ç╨┤╨╗╨╛╨▓╤ü╨║╨░╤Å ╨╛╨▒╨╗╨░╤ü╤é╤î"], ["TA", "╨ó╨░╤é╨░╤Ç╤ü╤é╨░╨╜"], ["NVS", "╨¥╨╛╨▓╨╛╤ü╨╕╨▒╨╕╤Ç╤ü╨║"]]}, "BR": {"lang": "pt", "hl": "pt-BR", "ceid": "BR:pt-419", "regions": [["SP", "S├úo Paulo"], ["RJ", "Rio de Janeiro"], ["MG", "Minas Gerais"], ["BA", "Bahia"], ["RS", "Rio Grande do Sul"], ["PR", "Paran├í"], ["PE", "Pernambuco"]]}, "ZA": {"lang": "en", "hl": "en-ZA", "ceid": "ZA:en", "regions": [["GP", "Gauteng"], ["WC", "Western Cape"], ["KZN", "KwaZulu-Natal"], ["EC", "Eastern Cape"], ["FS", "Free State"], ["LP", "Limpopo"]]}, "AE": {"lang": "ar", "hl": "ar", "ceid": "AE:ar", "regions": [["DU", "╪»╪¿┘è"], ["AZ", "╪ú╪¿┘ê╪╕╪¿┘è"], ["SH", "╪º┘ä╪┤╪º╪▒┘é╪⌐"], ["AJ", "╪╣╪¼┘à╪º┘å"], ["RK", "╪▒╪ú╪│ ╪º┘ä╪«┘è┘à╪⌐"], ["FU", "╪º┘ä┘ü╪¼┘è╪▒╪⌐"]]}, "SA": {"lang": "ar", "hl": "ar", "ceid": "SA:ar", "regions": [["RI", "╪º┘ä╪▒┘è╪º╪╢"], ["MK", "┘à┘â╪⌐"], ["MD", "╪º┘ä┘à╪»┘è┘å╪⌐ ╪º┘ä┘à┘å┘ê╪▒╪⌐"], ["EP", "╪º┘ä┘à┘å╪╖┘é╪⌐ ╪º┘ä╪┤╪▒┘é┘è╪⌐"], ["AS", "╪╣╪│┘è╪▒"], ["QS", "╪º┘ä┘é╪╡┘è┘à"]]}, "SG": {"lang": "en", "hl": "en-SG", "ceid": "SG:en", "regions": [["CEN", "Central Singapore"], ["EST", "East Singapore"], ["NOR", "North Singapore"], ["WST", "West Singapore"], ["JUR", "Jurong"], ["WDL", "Woodlands Singapore"]]}, "MY": {"lang": "ms", "hl": "ms-MY", "ceid": "MY:ms", "regions": [["SGR", "Selangor"], ["KUL", "Kuala Lumpur"], ["JHR", "Johor"], ["PNG", "Pulau Pinang"], ["SBH", "Sabah"], ["SWK", "Sarawak"], ["PRK", "Perak"]]}, "NZ": {"lang": "en", "hl": "en-NZ", "ceid": "NZ:en", "regions": [["AUK", "Auckland"], ["WGN", "Wellington"], ["CAN", "Canterbury"], ["WKO", "Waikato"], ["OTA", "Otago"], ["BOP", "Bay of Plenty"]]}, "KR": {"lang": "ko", "hl": "ko", "ceid": "KR:ko", "regions": [["11", "∞ä£∞Ü╕"], ["26", "δ╢Ç∞é░"], ["41", "Ω▓╜Ω╕░δÅä"], ["28", "∞¥╕∞▓£"], ["27", "δîÇΩ╡¼"], ["30", "δîÇ∞áä"], ["29", "Ω┤æ∞ú╝"]]}, "IT": {"lang": "it", "hl": "it", "ceid": "IT:it", "regions": [["LOM", "Lombardia"], ["LAZ", "Lazio"], ["CAM", "Campania"], ["SIC", "Sicilia"], ["VEN", "Veneto"], ["PIE", "Piemonte"], ["TOS", "Toscana"], ["EMR", "Emilia-Romagna"]]}, "ES": {"lang": "es", "hl": "es", "ceid": "ES:es", "regions": [["MD", "Madrid"], ["CT", "Catalu├▒a"], ["AN", "Andaluc├¡a"], ["VC", "Comunidad Valenciana"], ["GA", "Galicia"], ["PV", "Pa├¡s Vasco"], ["CL", "Castilla y Le├│n"]]}, "NL": {"lang": "nl", "hl": "nl", "ceid": "NL:nl", "regions": [["NH", "Noord-Holland"], ["ZH", "Zuid-Holland"], ["UT", "Utrecht"], ["NB", "Noord-Brabant"], ["GE", "Gelderland"], ["GR", "Groningen"], ["LI", "Limburg"]]}}')


async def hero_regions(c):
    import re, html as _h
    from email.utils import parsedate_to_datetime
    sem = asyncio.Semaphore(6)

    def clean(x):
        x = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", x or "", flags=re.S)
        return _h.unescape(re.sub(r"<[^>]+>", " ", _h.unescape(x))).strip()

    async def region(cc, ed, code, name):
        q = urllib.parse.quote(name + " when:6h")
        url = f"https://news.google.com/rss/search?q={q}&hl={urllib.parse.quote(ed['hl'])}&gl={cc}&ceid={urllib.parse.quote(ed['ceid'])}"
        async with sem:
            try:
                r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                if r.status_code != 200:
                    return []
            except Exception:  # noqa: BLE001
                return []
        out = []
        for it in re.findall(r"<item>(.*?)</item>", r.text, flags=re.S)[:8]:
            g = lambda t: (re.search(rf"<{t}[^>]*>(.*?)</{t}>", it, flags=re.S) or [None, ""])[1]
            title, src = clean(g("title")), clean(g("source"))
            if src and title.endswith(" - " + src):
                title = title[: -len(src) - 3]
            try:
                pub = parsedate_to_datetime(g("pubDate")).astimezone(timezone.utc).isoformat()
            except Exception:  # noqa: BLE001
                continue
            link = clean(g("link"))
            out.append({"article_id": "hero_" + hashlib.sha1(link.encode()).hexdigest()[:10], "title": title, "text": title,
                        "summary": "", "link": link, "source": src or "Google News", "category": "state",
                        "published_at": pub, "country": cc, "state": code, "state_name": name, "hero_kind": "state",
                        "hero_feed": code, "hero_lang": ed["lang"]})
        return out

    os.makedirs(OUT + "/hero", exist_ok=True)
    for cc, ed in HERO_REGIONS.items():
        lists = await asyncio.gather(*(region(cc, ed, code, name) for code, name in ed["regions"]))
        seen, arts = set(), []
        for l in lists:
            for a in l[:6]:
                k = a["title"].lower()[:70]
                if k and k not in seen:
                    seen.add(k); arts.append(a)
        arts.sort(key=lambda a: a["published_at"], reverse=True)
        with open(f"{OUT}/hero/{cc}.json", "w") as fh:
            json.dump({"country": cc, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "states": [{"code": a, "name": b} for a, b in ed["regions"]], "articles": arts}, fh,
                      ensure_ascii=False, separators=(",", ":"))


async def main():
    os.makedirs(OUT + "/k", exist_ok=True); os.makedirs(OUT + "/x", exist_ok=True)
    keys, stats, expand = {}, {"ok": 0, "fail": 0, "failed": []}, {}
    sem = asyncio.Semaphore(CONC)
    t0 = time.time()
    async with httpx.AsyncClient(timeout=90, follow_redirects=False, trust_env=False) as c:
        async def one(p):
            async with sem:
                for attempt in range(2):
                    try:
                        r = await c.get(BASE + p)
                        if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                            txt = r.text.replace(BASE, ORIGIN_MARK).replace("http://localhost:8001", ORIGIN_MARK)
                            d = json.loads(txt)
                            if isinstance(d, dict) and "items" in d and "playlist" in p:
                                for it in d["items"]:
                                    if it.get("body") and it.get("link"):
                                        lang = urllib.parse.parse_qs(urllib.parse.urlsplit(p).query).get("language", ["en"])[0]
                                        expand[(lang, it["link"])] = {"expanded_content": it["body"], "title": it.get("spoken_title") or it.get("title")}
                                    # no audio in the snapshot: the page reads the story with its own voice
                                    it.pop("audio_url", None); it["ready"] = False
                                d["ready"] = 0
                            qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(p).query))
                            if urllib.parse.urlsplit(p).path == "/api/news" and qs.get("category") and isinstance(d, dict):
                                # validation: a topic list keeps only stories of that topic (2026-12-24)
                                C = qs["category"].lower()
                                arts = d.get("articles") or []
                                d["articles"] = [a for a in arts if str(a.get("category", "")).lower() == C]
                                d["total"] = len(d["articles"]); d["category_applied"] = C
                                if len(d["articles"]) != len(arts):
                                    stats.setdefault("category_dropped", {})[C] = len(arts) - len(d["articles"])
                            k = canonical(p)
                            f = fname(k)
                            with open(OUT + "/" + f, "w") as fh:
                                json.dump(d, fh, ensure_ascii=False, separators=(",", ":"))
                            keys[k] = f; stats["ok"] += 1
                            return
                        last = r.status_code
                    except Exception as e:  # noqa: BLE001
                        last = type(e).__name__
                    await asyncio.sleep(2)
                stats["fail"] += 1; stats["failed"].append([p, last])

        js = jobs()
        await asyncio.gather(*(one(p) for p in js))
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True, trust_env=False) as hc:
                await hero_regions(hc)
        except Exception as e:  # noqa: BLE001
            print("hero regions failed:", type(e).__name__)
        # intro sounds (small, rarely change)
        for L in LANGS:
            for g in ("female", "male"):
                try:
                    r = await c.get(f"{BASE}/api/news/intro/{L}/{g}.mp3?v=2")
                    if r.status_code == 200 and len(r.content) > 1000:
                        os.makedirs(f"{OUT}/b/intro/{L}", exist_ok=True)
                        open(f"{OUT}/b/intro/{L}/{g}.mp3", "wb").write(r.content)
                except Exception:  # noqa: BLE001
                    pass
    for (lang, link), v in expand.items():
        f = "x/" + hashlib.sha1(f"{lang}|{link}".encode()).hexdigest()[:24] + ".json"
        with open(OUT + "/" + f, "w") as fh:
            json.dump(v, fh, ensure_ascii=False, separators=(",", ":"))
    card = os.environ.get("CARD")
    if card and os.path.exists(card):
        from PIL import Image
        im = Image.open(card).convert("RGB").resize((1280, 716))
        os.makedirs(OUT + "/b", exist_ok=True)
        im.save(OUT + "/b/card.jpg", "JPEG", quality=85)
    stats.update(jobs=len(js), seconds=round(time.time() - t0), expand=len(expand))
    idx = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "keys": keys, "stats": stats}
    json.dump(idx, open(OUT + "/index.json", "w"), ensure_ascii=False, indent=0)
    print(json.dumps({k: v for k, v in stats.items() if k != "failed"}), "failed:", stats["failed"][:20])
    if stats["ok"] < len(js) * 0.5:
        sys.exit(2)


if __name__ == "__main__":
    asyncio.run(main())
