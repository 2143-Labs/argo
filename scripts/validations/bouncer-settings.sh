#!/usr/bin/env bash
# Every CrowdSec bouncer Middleware must carry the same two settings, because they are
# copied across four files (eight including the openbao Helm values string) and one copy
# left behind is enough to break the edge:
#
#   updateMaxFailure: -1  fail open when the LAPI is unreachable. The plugin's default
#     (0) flips a package-global health flag on the first failed stream poll, and every
#     stream-gated host then answers 403 until a poll succeeds (measured 2026-11-27
#     08:36-08:42: ~77 requests on three hosts).
#   banFilePath           a blocked person gets a page that says the site is up and the
#     block expires, instead of a bare 403 that reads as an outage. The plugin parses the
#     path inside New() and Traefik runs abortOnPluginFailure: true, so the path must name
#     a file that exists on every node: workloads/traefik-plugin/ban.html, mounted by the
#     closet HelmChartConfig at /etc/traefik/ban-page.
#
# The number of copies is asserted too, so a new Middleware cannot arrive unguarded.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

want_banpage=/etc/traefik/ban-page/ban.html
files=(
  workloads/gateway/templates/security-middlewares.yaml
  workloads/pocket-id/templates/security-middlewares.yaml
  workloads/stalwart/security-middlewares.yaml
)

emit() { # emit <file> <yq path to the documents>
  yq e -N "$2 | select(.kind == \"Middleware\") | select(.spec.plugin.bouncer) \
    | .metadata.name + \"\t\" + (.spec.plugin.bouncer.updateMaxFailure // \"unset\" | tostring) \
    + \"\t\" + (.spec.plugin.bouncer.banFilePath // \"unset\")" "$1"
}

fail=0
n=0
check() { # check <origin> <name> <updateMaxFailure> <banFilePath>
  n=$((n + 1))
  [[ "$3" == "-1" ]] || { echo "::error file=$1::Middleware $2 has updateMaxFailure=$3, want -1"; fail=1; }
  [[ "$4" == "$want_banpage" ]] || { echo "::error file=$1::Middleware $2 has banFilePath=$4, want $want_banpage"; fail=1; }
}

for f in "${files[@]}"; do
  [[ -f "$f" ]] || { echo "::error file=$f::missing"; fail=1; continue; }
  while IFS=$'\t' read -r name maxfail banpage; do
    [[ -z "$name" ]] && continue
    check "$f" "$name" "$maxfail" "$banpage"
  done < <(emit "$f" '.')
done

while IFS=$'\t' read -r name maxfail banpage; do
  [[ -z "$name" ]] && continue
  check apps/openbao.yaml "$name" "$maxfail" "$banpage"
done < <(emit apps/openbao.yaml '.spec.source.helm.values | from_yaml | .extraObjects[]')

[[ "$n" -eq 7 ]] || { echo "::error::found $n CrowdSec bouncer Middlewares, expected 7"; fail=1; }

# The page the path points at has to be in the cluster, and it reaches the nodes as a
# ConfigMap from this directory (GeneratorOptions.disableNameSuffixHash, so the name is
# stable and the HelmChartConfig can name it).
gen=$(yq e -N '.configMapGenerator | map(select(.name == "traefik-ban-page")) | .[0] | .files[]' workloads/traefik-plugin/kustomization.yaml)
[[ "$gen" == "ban.html" ]] || { echo "::error file=workloads/traefik-plugin/kustomization.yaml::no traefik-ban-page generator with ban.html"; fail=1; }
[[ -s workloads/traefik-plugin/ban.html ]] || { echo "::error file=workloads/traefik-plugin/ban.html::missing or empty"; fail=1; }

[[ "$fail" -eq 0 ]] || exit 1
echo "bouncer-settings OK: $n middlewares, ban page $want_banpage"
