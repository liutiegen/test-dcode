#!/usr/bin/env bash
# Poll the RECON run inside dcode-main; print progress summary.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="$ROOT/artifacts/state.env"
KC=$(grep "^KUBECONFIG_PATH=" "$STATE" | cut -d= -f2)
STAMP=$(grep "^RECON_STAMP=" "$STATE" | cut -d= -f2)
kubectl --kubeconfig "$KC" -n dcode exec dcode-main -- bash -c "
tail -6 /data/out/runs/$STAMP/recon_run.log
echo '--- results so far ---'
python - <<'EOF'
import json
rs = json.load(open('/data/out/runs/$STAMP/recon_results.json'))
from collections import defaultdict
agg = defaultdict(list)
for r in rs: agg[r['arm']].append(r)
for arm, items in agg.items():
    n=len(items); mean=sum(i['score'].get('score',0) for i in items)/n
    acc=sum(1 for i in items if i['score'].get('correct'))/n
    wall=sum(i['wall_seconds'] for i in items)
    print(f'{arm}: n={n} score={mean:.3f} acc={acc:.1%} wall={wall:.0f}s')
EOF"