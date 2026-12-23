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
