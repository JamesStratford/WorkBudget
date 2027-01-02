#!/usr/bin/env bash
# Needs Bend 2 and lawcheck. The Python tests replay the same table against the real ledger.
set -euo pipefail
cd "$(dirname "$0")"
export BEND_NO_TELEMETRY=1
lawcheck LAWS.bend --strict --jobs 1 --seed 7 --timeout 5000
bend PROOF.bend --verdict
diff -u replay.txt <(bend table.bend | sed '/^$/d')
echo "The proofs hold and the replay table is current."
