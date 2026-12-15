#!/usr/bin/env bash
# Temporary diagnostic for the single OPT-125M test on a GitHub-hosted KinD runner.
set -u
declare -A restarts
while true; do
  while read -r ns pod uid count; do
    [[ -n "$uid" ]] || continue
    stamp=$(date -u --iso-8601=seconds)
    # Read the pod-level counters on the node. They include child containers
    # and survive individual container restarts on cgroup v2.
    docker exec -i kind-control-plane sh -s -- "$uid" <<'NODE' | sed "s/^/$stamp $pod /"
uid=$1
cg=$(find /sys/fs/cgroup -type d \( -name "*pod${uid}" -o -name "*pod$(echo "$uid" | tr - _).slice" \) -print -quit 2>/dev/null)
if [ -r "$cg/memory.events" ] && [ -n "$cg" ]; then
  awk '{printf "%s=%s ", $1, $2} END {print ""}' "$cg/memory.events"
  if [ -r "$cg/memory.peak" ]; then echo "peak_bytes=$(cat "$cg/memory.peak")"; fi
else
  echo 'pod memory counters unavailable'
fi
NODE
    if (( count > ${restarts[$uid]:-0} )); then
      printf '%s %s restart=%s\n' "$stamp" "$pod" "$count"
      kubectl logs -n "$ns" "$pod" --previous -c main --timestamps --tail=180 || continue
      restarts[$uid]=$count
    fi
  done < <(kubectl get pods -A -o json | jq -r '.items[] | select(.metadata.namespace | startswith("e2e-test-llm-inference-service-")) | . as $p | .status.containerStatuses[]? | select(.name == "main" and (.image | contains("vllm-openai-cpu"))) | [$p.metadata.namespace, $p.metadata.name, $p.metadata.uid, .restartCount] | @tsv')
  sleep 5
done
