# bbnb-news-data
Read-only snapshots of the public BBNB News API (www.bbnb.news), used while the backend has no host.
- `.github/workflows/snapshot.yml` runs every ~20 min: starts the BBNB backend (private repo, read-only deploy key),
  saves the public GET answers with `snapshot/gen.py`, force-pushes them to the `data` branch.
- `worker/worker.mjs` is the Cloudflare Worker `bbnb-api` (bbnb-api.paramjyothisribhagavan.workers.dev) that serves
  them on the old `/api/...` paths. Write/admin endpoints answer 503 (read-only mode).
Contains public news data only; no secrets.
