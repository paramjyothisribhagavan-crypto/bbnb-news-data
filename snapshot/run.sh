#!/bin/bash
# Thin shell only (2026-12-31 code shield): no project code in this public repo.
# Snapshot code lives in the PRIVATE bbnb-news repo (deploy/snapshot) and is
# fetched at run time with the read-only deploy key already in repo secrets.
# News pipeline, schedule and publishing are unchanged.
set -euo pipefail
mkdir -p ~/.ssh && printf '%s\n' "$BBNB_DEPLOY_KEY" > ~/.ssh/id_bbnb && chmod 600 ~/.ssh/id_bbnb
export GIT_SSH_COMMAND="ssh -i ~/.ssh/id_bbnb -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes"
rm -rf priv && git clone -q --depth 1 --filter=blob:none --sparse git@github.com:paramjyothisribhagavan-crypto/bbnb-news.git priv
(cd priv && git sparse-checkout set deploy/snapshot >/dev/null)
bash priv/deploy/snapshot/run.sh
