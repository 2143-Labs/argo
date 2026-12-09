#!/usr/bin/env bash
# No CrowdSec agent scenario may ban on an app's response code or on request volume
# alone: a 401/403/404 is a valid answer to a valid user, and a fast page load is not
# an attack. The three hub items that did (http-generic-bf with LePresidente 401/403
# brute force, http-probing, http-crawl-non_statics) must stay in DISABLE_SCENARIOS,
# and no scenario defined in this repo may read a status code. Measured 2026-12-07:
# 115 bans in 5 days from those three, 110 duplicating a signature ban, the other 5
# bots. docs/public-edge.md; board #758.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

ds=workloads/crowdsec-agent/agent-daemonset.yaml
required=(crowdsecurity/http-generic-bf crowdsecurity/http-probing crowdsecurity/http-crawl-non_statics)
fail=0

[[ -f "$ds" ]] || { echo "::error::$ds not found; refusing to pass"; exit 1; }
v=$(yq e -N '.spec.template.spec.containers[] | select(.name=="crowdsec-agent") | .env[] | select(.name=="DISABLE_SCENARIOS") | .value' "$ds")
if [[ -z "$v" || "$v" == "null" ]]; then
  echo "::error file=$ds::container crowdsec-agent has no DISABLE_SCENARIOS; response-code and volume scenarios would ban real users"
  exit 1
fi
for s in "${required[@]}"; do
  if [[ " $v " != *" $s "* ]]; then
    echo "::error file=$ds::DISABLE_SCENARIOS does not list $s; it bans on a response code or volume alone"
    fail=1
  fi
done

shopt -s nullglob
files=(workloads/crowdsec-agent/*.yaml)
n=0
for f in "${files[@]}"; do
  while IFS=$'\t' read -r name filter; do
    [[ -z "$name" ]] && continue
    n=$((n + 1))
    if [[ "$filter" =~ http_status|Parsed\.status|OriginStatus ]]; then
      echo "::error file=$f::scenario $name reads a response code in its filter; no repo scenario may ban on one"
      fail=1
    fi
  done < <(yq e -N 'select(.kind == "ConfigMap") | .data[] | from_yaml | select(tag == "!!map" and has("type")) | [.name, .filter] | @tsv' "$f")
done

[[ "$n" -gt 0 ]] || { echo "::error::scanned 0 scenarios in workloads/crowdsec-agent; refusing to pass"; exit 1; }
[[ "$fail" -eq 0 ]] || exit 1
echo "agent-no-response-bans OK: ${#required[@]} disabled, $n scenarios scanned"
