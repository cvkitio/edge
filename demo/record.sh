#!/usr/bin/env bash
# Record the demo's vision verdicts: cvkit-verify in record mode against the demo NATS, from this machine (never in
# the public namespace, which has no internet). Resumable: a moment already recorded is answered from the file, and
# the spend cap (verify-record.toml max_usd, make_configs.py --record-usd) counts everything the file has cost.
#
#   OPENROUTER_API_KEY=... demo/record.sh <demo dir> [minutes]     default 65: one loop of the hour-long feeds
#
# Then publish the recording to the demo (deploy.sh does it too): demo/deploy.sh <demo dir>
# MIN_KEY_USD (default 0): don't start, and stop, when the key's remaining credit falls below this.
# KUBE_CONTEXT (default nas01), NAMESPACE (default cvkit-demo), PORT (default 14222, as verify-record.toml says).
set -euo pipefail
DEMO=$(cd "${1:?usage: demo/record.sh <demo dir> [minutes]}" && pwd)
MINUTES=${2:-65}
cd "$(dirname "$0")/.."
CTX=${KUBE_CONTEXT:-nas01}
NS=${NAMESPACE:-cvkit-demo}
PORT=${PORT:-14222}
MIN_KEY_USD=${MIN_KEY_USD:-0}
[ -n "${OPENROUTER_API_KEY:-}" ] || { echo "OPENROUTER_API_KEY is not set" >&2; exit 1; }
[ -f "$DEMO/verify-record.toml" ] || { echo "$DEMO/verify-record.toml missing: run demo/make_configs.py" >&2; exit 1; }

credit() {   # the key's remaining credit in US$, or "" when it has no limit
  curl -fsS -H "Authorization: Bearer $OPENROUTER_API_KEY" https://openrouter.ai/api/v1/key |
    python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; r=d.get("limit_remaining"); print("" if r is None else r)'
}
low() { local c; c=$(credit); [ -n "$c" ] && python3 -c "import sys; sys.exit(0 if $c < $MIN_KEY_USD else 1)"; }
low && { echo "key credit below \$$MIN_KEY_USD: not recording" >&2; exit 1; }

kubectl --context "$CTX" -n "$NS" port-forward svc/nats "$PORT:4222" >/dev/null 2>&1 &
PF=$!
VP=
trap 'kill $PF 2>/dev/null; [ -z "$VP" ] || kill -KILL -- "-$VP" 2>/dev/null || true' EXIT
sleep 3
setsid uv run -q --no-project --with-editable ./components/verify cvkit-verify -c "$DEMO/verify-record.toml" &
VP=$!
end=$(( $(date +%s) + MINUTES * 60 ))
while kill -0 "$VP" 2>/dev/null && [ "$(date +%s)" -lt "$end" ]; do
  sleep 60
  if low; then echo "key credit below \$$MIN_KEY_USD: stopping" >&2; break; fi
done
kill -TERM -- "-$VP" 2>/dev/null || true      # its own process group: uv and cvkit-verify
for _ in $(seq 20); do kill -0 "$VP" 2>/dev/null || break; sleep 1; done
kill -KILL -- "-$VP" 2>/dev/null || true
wait "$VP" 2>/dev/null || true
n=$(wc -l < "$DEMO/vision-cache.jsonl" 2>/dev/null || echo 0)
cost=$(python3 -c "import json,sys; print(round(sum(json.loads(l).get('cost') or 0 for l in open(sys.argv[1])), 4))" \
  "$DEMO/vision-cache.jsonl" 2>/dev/null || echo 0)
echo "recorded: $n verdict(s), \$$cost in all, in $DEMO/vision-cache.jsonl"
