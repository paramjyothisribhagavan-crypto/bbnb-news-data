// BBNB News read-only API (snapshot mode), 2026-12-12.
// Render suspended bbnb-api (free bandwidth). A GitHub Actions job in bbnb-news-data runs the real backend every
// ~20 min and commits its public GET answers to the `data` branch; this Worker serves them on the old /api/... paths.
// Canonical key must match snapshot/gen.py: path + "?" + sorted k=v (minus IGNORE), file k/<sha1[:24]>.json.
const DATA = "https://raw.githubusercontent.com/paramjyothisribhagavan-crypto/bbnb-news-data/data/";
const IGNORE = new Set(["v", "prepare", "limit", "_", "t"]);
const MARK = "__BBNB_API__";
const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
  "Access-Control-Allow-Headers": "*",
  "Access-Control-Max-Age": "86400",
};
const UA = "Mozilla/5.0 (compatible; BBNBNewsBot/1.0; +https://www.bbnb.news)";

async function sha1(s) {
  const b = await crypto.subtle.digest("SHA-1", new TextEncoder().encode(s));
  return [...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, "0")).join("").slice(0, 24);
}
function canonical(path, params) {
  const q = [];
  for (const [k, v] of params) if (!IGNORE.has(k) && v !== "") q.push(`${k}=${v}`);
  q.sort();
  return path + (q.length ? "?" + q.join("&") : "");
}
async function data(file, ttl = 60) {
  const r = await fetch(DATA + file, { cf: { cacheTtl: ttl, cacheEverything: true } });
  return r.ok ? r : null;
}
async function snap(path, params) {
  const r = await data("k/" + (await sha1(canonical(path, params))) + ".json");
  return r ? await r.text() : null;
}
function json(body, status = 200, extra = {}) {
  return new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": status === 200 ? "public, max-age=60" : "no-store", ...CORS, ...extra },
  });
}
const readOnly = () => json({ detail: "BBNB News is in read-only mode for now. This feature is paused." }, 503);

async function gnewsUrl(u) {
  // news.google.com/rss/articles/... -> publisher URL (same decode as backend hero_images.gnews_url).
  // Without this, ogImage() scrapes Google News itself and returns its generic placeholder.
  try {
    const aid = u.split("/articles/")[1].split("?")[0];
    const r = await fetch(`https://news.google.com/rss/articles/${aid}`, { headers: { "User-Agent": UA }, cf: { cacheTtl: 86400 } });
    const html = await r.text();
    const sg = html.match(/data-n-a-sg="([^"]+)"/), ts = html.match(/data-n-a-ts="([^"]+)"/);
    if (!sg || !ts) return null;
    const req = ["Fbv4je", `["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],"${aid}",${ts[1]},"${sg[1]}"]`];
    const r2 = await fetch("https://news.google.com/_/DotsSplashUi/data/batchexecute", {
      method: "POST", headers: { "User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body: new URLSearchParams({ "f.req": JSON.stringify([[req]]) }), cf: { cacheTtl: 86400 },
    });
    const out = JSON.parse(JSON.parse((await r2.text()).split("\n\n")[1])[0][2])[1];
    return typeof out === "string" && out.startsWith("http") && !out.includes("news.google.com") ? out : null;
  } catch (e) { return null; }
}
async function ogImage(u) {
  try {
    if (u.includes("news.google.com")) u = (await gnewsUrl(u)) || u;
    const r = await fetch(u, { headers: { "User-Agent": UA, Accept: "text/html" }, redirect: "follow", cf: { cacheTtl: 86400 } });
    if (!r.ok || !(r.headers.get("content-type") || "").includes("html")) return null;
    let img = null;
    const take = (el) => { if (!img) { const c = el.getAttribute("content"); if (c && /^https?:\/\//.test(c)) img = c; } };
    await new HTMLRewriter()
      .on('meta[property="og:image"]', { element: take })
      .on('meta[name="twitter:image"]', { element: take })
      .transform(r).arrayBuffer();
    return img;
  } catch (e) { return null; }
}

async function handleGet(url, ctx, req) {
  const p = url.pathname;
  const params = [...url.searchParams.entries()];
  const origin = url.origin;
  if (p === "/" || p === "/api" || p === "/api/" || p === "/api/health" || p === "/health") {
    const r = await data("index.json", 30);
    let gen = null; try { gen = r ? (await r.json()).generated : null; } catch (e) { /* none */ }
    return json({ status: "healthy", mode: "snapshot", generated: gen });
  }
  if (p === "/api/news/img") {
    const u = url.searchParams.get("u") || "";
    const img = u ? await ogImage(u) : null;
    if (img) return new Response(null, { status: 302, headers: { Location: img, "cache-control": "public, max-age=86400", "X-Image-Source": "article", ...CORS } });
    const q = new URLSearchParams({ t: url.searchParams.get("t") || "news", c: url.searchParams.get("c") || "", u, s: url.searchParams.get("s") || "" });
    return new Response(null, { status: 302, headers: { Location: `/api/news/ai-image?${q}`, "cache-control": "public, max-age=3600", ...CORS } });
  }
  if (p === "/api/news/ai-image") {
    const r = await data("b/card.jpg", 86400);
    if (!r) return new Response("", { status: 404, headers: CORS });
    return new Response(r.body, { headers: { "content-type": "image/jpeg", "cache-control": "public, max-age=3600", "X-Image-Source": "bbnb-card", ...CORS } });
  }
  let m = p.match(/^\/api\/news\/intro\/([a-z]{2,4})\/(female|male)\.mp3$/);
  if (m) {
    const r = (await data(`b/intro/${m[1]}/${m[2]}.mp3`, 86400)) || (await data(`b/intro/en/${m[2]}.mp3`, 86400));
    if (!r) return new Response("", { status: 404, headers: CORS });
    return new Response(r.body, { headers: { "content-type": "audio/mpeg", "cache-control": "public, max-age=86400", ...CORS } });
  }
  if (!p.startsWith("/api/")) return json({ detail: "Not found" }, 404);

  let body = await snap(p, params);
  let filterCat = null;
  const lang = url.searchParams.get("language");
  if (!body && lang && lang !== "en") body = await snap(p, params.map(([k, v]) => [k, k === "language" ? "en" : v]));
  const TOPIC = new Set(["general", "india", "world", "politics", "business", "technology", "entertainment", "sports", "science", "health"]);
  const cat = (url.searchParams.get("category") || "").toLowerCase();
  if (!body && p === "/api/news" && TOPIC.has(cat)) {
    // 2026-12-24 (owner: Business/Technology/Sports pages showed state news): a topic page reads the topic's own
    // snapshot (saved without location), never the state's list
    const noLoc = params.filter(([k]) => k !== "location");
    body = (await snap(p, noLoc)) || (lang && lang !== "en" ? await snap(p, noLoc.map(([k, v]) => [k, k === "language" ? "en" : v])) : null);
    if (!body) filterCat = cat;
  }
  if (!body && p === "/api/news" && url.searchParams.get("category")) {
    // category page for a state: the state's list filtered to that category
    filterCat = url.searchParams.get("category").toLowerCase();
    const rest = params.filter(([k]) => k !== "category");
    body = (await snap(p, rest)) || (lang && lang !== "en" ? await snap(p, rest.map(([k, v]) => [k, k === "language" ? "en" : v])) : null);
  }
  if (!body && p === "/api/news" && url.searchParams.get("location") && !url.searchParams.get("query")) {
    body = await snap(p, params.filter(([k]) => k !== "location"));
  }
  if (!body) return readOnly();
  body = body.split(MARK).join(origin);
  const limit = parseInt(url.searchParams.get("limit") || "0", 10);
  const topicPage = p === "/api/news" && TOPIC.has(cat) && !url.searchParams.get("query");
  if (limit > 0 || filterCat || topicPage) {
    try {
      const d = JSON.parse(body);
      for (const f of ["articles", "items", "news"]) {
        if (d && Array.isArray(d[f])) {
          if (filterCat) {
            const only = d[f].filter((a) => String(a.category || "").toLowerCase() === filterCat);
            if (only.length >= 4 || TOPIC.has(filterCat)) d[f] = only; // a topic page never shows other news
          }
          if (limit > 0) d[f] = d[f].slice(0, limit);
          if (typeof d.total === "number") d.total = d[f].length;
          if (topicPage) { d.category_applied = cat; d.data_complete = !filterCat; } // filterCat = no topic snapshot yet
        }
      }
      body = JSON.stringify(Array.isArray(d) && limit > 0 ? d.slice(0, limit) : d);
    } catch (e) { /* serve as is */ }
  }
  return json(body);
}

async function handlePost(url, req) {
  if (url.pathname === "/api/ai/expand-article") {
    let b = {}; try { b = await req.json(); } catch (e) { /* none */ }
    const link = b.link || "";
    const lang = b.language || "en";
    if (link) {
      const r = (await data("x/" + (await sha1(`${lang}|${link}`)) + ".json", 300));
      if (r) return json(await r.text());
    }
    return readOnly();
  }
  return readOnly();
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    try {
      if (req.method === "GET" || req.method === "HEAD") return await handleGet(url, ctx, req);
      if (req.method === "POST") return await handlePost(url, req);
      return readOnly();
    } catch (e) {
      return json({ detail: "temporary error" }, 503);
    }
  },
};
