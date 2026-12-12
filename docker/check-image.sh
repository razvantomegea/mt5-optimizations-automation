#!/usr/bin/env bash
# Fail if an optimizer image carries EA material it must never ship.
#   packages/position-relay-portfolio-optimizer/docker/check-image.sh IMAGE [EXPECTED_VERSION]
# Run from the monorepo root. Forbidden names are the stems of the repo's EA
# sources (EAs/**/*.mq5, *.mqh) plus PRIVATE_EA_NAMES (space separated), minus
# EAs the optimizer drives by name. They are matched case-insensitively against
# image labels, ENV, every path, and the bytes of every file under /opt and /data.
set -euo pipefail

image="${1:?usage: check-image.sh IMAGE [EXPECTED_VERSION]}"
expected_version="${2:-}"
allowed_names=" PortfolioFeasibilityProbe "

names=()
while IFS= read -r name; do
  [[ -n "$name" && "$allowed_names" != *" $name "* ]] && names+=("$name")
done < <(
  {
    git ls-files -- 'EAs/*.mq5' 'EAs/**/*.mq5' 'EAs/*.mqh' 'EAs/**/*.mqh' | sed -E 's#.*/##; s#\.mq[5h]$##'
    tr ' ' '\n' <<<"${PRIVATE_EA_NAMES:-}"
  } | sort -u
)
if [[ ${#names[@]} -eq 0 ]]; then
  echo "No EA names to check; run from the monorepo root or set PRIVATE_EA_NAMES" >&2
  exit 1
fi

metadata="$(docker image inspect --format '{{json .Config.Labels}} {{json .Config.Env}}' "$image")"
metadata="${metadata,,}"
for name in "${names[@]}"; do
  if [[ "$metadata" == *"${name,,}"* ]]; then
    echo "Image labels or ENV mention $name" >&2
    exit 1
  fi
done

docker run --rm -i --entrypoint bash \
  -e "EXPECTED_VERSION=$expected_version" \
  -e "FORBIDDEN_NAMES=${names[*]}" \
  "$image" -s <<'IN_CONTAINER'
set -euo pipefail
fail() { echo "FAIL: $*" >&2; exit 1; }
first() { find "$@" -print -quit 2>/dev/null; }

if [[ -n "$EXPECTED_VERSION" ]]; then
  [[ "${OPTIMIZER_IMAGE_VERSION:-}" == "$EXPECTED_VERSION" ]] || fail "OPTIMIZER_IMAGE_VERSION=${OPTIMIZER_IMAGE_VERSION:-} != $EXPECTED_VERSION"
fi
[[ -f /opt/optimizer/mt5_heartbeat.py ]] || fail "missing /opt/optimizer/mt5_heartbeat.py"
[[ -f /opt/optimizer/mql5/TickPrefetch.mq5 ]] || fail "missing /opt/optimizer/mql5/TickPrefetch.mq5"
[[ -f /opt/optimizer/mql5/SymbolCatalog.mq5 ]] || fail "missing /opt/optimizer/mql5/SymbolCatalog.mq5"
[[ ! -e /opt/eas ]] || fail "/opt/eas exists; EA sources must be mounted, not baked"

hit="$(first /opt/optimizer -name .git)"; [[ -z "$hit" ]] || fail "git metadata: $hit"
hit="$(first /opt/optimizer \( -name '.env*' -o -name '*.env' \))"; [[ -z "$hit" ]] || fail "env file: $hit"
hit="$(first /opt/optimizer \( -name 'test_*.py' -o -name conftest.py \))"; [[ -z "$hit" ]] || fail "test file: $hit"
hit="$(first /opt/optimizer/SetFiles -type f)"; [[ -z "$hit" ]] || fail "baked set file: $hit"
for path in configs generated_configs robustness_check validate_staging mt5_batch_runs.csv; do
  [[ ! -e "/opt/optimizer/$path" ]] || fail "local artifact: /opt/optimizer/$path"
done

# MetaQuotes' stock MQL5 tree and Wine-installed forex SymbolSets are vendor
# files. The optimizer's own TickPrefetch script is also expected.
# /data is a VOLUME: a separate mount at run time, but its image content is
# copied into every new container, so it is scanned explicitly.
hit="$(first / /data -xdev \( -iname '*.mq5' -o -iname '*.mqh' -o -iname '*.ex5' -o -iname '*.set' \) \
  -not -path '/opt/mt5/MQL5/*' \
  -not -path '/opt/mt5/Profiles/SymbolSets/forex.*.set' \
  -not -path '/opt/wine-prefix/drive_c/*/Profiles/SymbolSets/forex.*.set' \
  -not -path /opt/optimizer/mql5/TickPrefetch.mq5 \
  -not -path /opt/optimizer/mql5/SymbolCatalog.mq5 -not -path '/proc/*')"
[[ -z "$hit" ]] || fail "MQL file outside the stock MT5 tree: $hit"

read -r -a names <<<"$FORBIDDEN_NAMES"
for name in "${names[@]}"; do
  hit="$(first / /data -xdev -iname "*${name}*" -not -path '/proc/*')"
  [[ -z "$hit" ]] || fail "path matches $name: $hit"
done
patterns=()
for name in "${names[@]}"; do patterns+=(-e "$name"); done
hit="$(grep -rlaiF "${patterns[@]}" /opt /data 2>/dev/null | head -n 1 || true)"
[[ -z "$hit" ]] || fail "file under /opt or /data mentions a forbidden EA name: $hit"
if env -u FORBIDDEN_NAMES | grep -qiF "${patterns[@]}"; then
  fail "container environment mentions a forbidden EA name"
fi

echo "Image content check passed (${#names[@]} EA names scanned)"
IN_CONTAINER
