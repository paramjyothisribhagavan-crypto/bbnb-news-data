#!/bin/bash
# Runs inside GitHub Actions (see .github/workflows/snapshot.yml). Secrets: BBNB_DEPLOY_KEY (read-only deploy key of the
# private bbnb-news repo), BBNB_API_ENV (backend env JSON). Nothing secret is printed; backend logs stay in a file.
set -euo pipefail
ROOT=$(pwd)
mkdir -p ~/.ssh && printf '%s\n' "$BBNB_DEPLOY_KEY" > ~/.ssh/id_bbnb && chmod 600 ~/.ssh/id_bbnb
export GIT_SSH_COMMAND="ssh -i ~/.ssh/id_bbnb -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes"
rm -rf src && git clone -q --depth 1 --filter=blob:none --sparse git@github.com:paramjyothisribhagavan-crypto/bbnb-news.git src
(cd src && git sparse-checkout set backend >/dev/null)
echo "backend commit: $(git -C src rev-parse --short HEAD)"
python -m pip install -q --disable-pip-version-check -r src/backend/requirements.txt httpx pillow
eval "$(python - <<'PY'
import json, os, shlex
for k, v in json.loads(os.environ["BBNB_API_ENV"]).items():
    print(f"export {k}={shlex.quote(v)}")
PY
)"
cd src/backend
python -m uvicorn server:app --host 127.0.0.1 --port 8001 > "$ROOT/backend.log" 2>&1 &
BE=$!
for i in $(seq 1 60); do curl -sf -m 3 http://127.0.0.1:8001/api/health >/dev/null && break; sleep 2; done
curl -sf -m 3 http://127.0.0.1:8001/api/health >/dev/null || { echo "backend did not start"; tail -c 2000 "$ROOT/backend.log" | grep -viE "mongodb\+srv|password|token|key" ; exit 1; }
cd "$ROOT"
OUT="$ROOT/out" CARD="$ROOT/src/backend/static/no_photo_card.jpg" python snapshot/gen.py
kill $BE || true
# publish: one commit on the orphan `data` branch, force-pushed (keeps the repo small)
cd out
git init -q -b data && git config user.name "bbnb-snapshot" && git config user.email "actions@users.noreply.github.com"
git add -A && git commit -q -m "snapshot $(date -u +%FT%TZ)"
git push -q -f "https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git" data
echo "published $(ls k | wc -l) answers"
