#!/bin/sh
# One hfwatch report from the local mainnet node. Usage: run.sh OUTDIR [TARGET_MAJOR]
set -eu
OUT=${1:?outdir}; TARGET=${2:-12}
DB=${HFWATCH_DB:-$HOME/cardano-my-node/db}
export CARDANO_NODE_SOCKET_PATH=${CARDANO_NODE_SOCKET_PATH:-$DB/socket}
mkdir -p "$OUT"
cardano-cli conway query tip --mainnet --output-json > "$OUT/tip.json"
cardano-cli conway query stake-distribution --mainnet --output-json > "$OUT/stake.json"
python3 "$(dirname "$0")/hfwatch.py" --db "$DB" --target "$TARGET" --epochs 2 \
  --tip "$OUT/tip.json" --stake "$OUT/stake.json" --network mainnet \
  --node "$(cardano-node --version 2>/dev/null | head -1 | cut -d' ' -f1-2 || echo cardano-node)" --out "$OUT/index" \
  ${HFWATCH_BACK_LINK:+--back-link "$HFWATCH_BACK_LINK"} ${HFWATCH_CANONICAL:+--canonical "$HFWATCH_CANONICAL"}
