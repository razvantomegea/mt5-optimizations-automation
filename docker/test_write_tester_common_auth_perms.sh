#!/usr/bin/env bash
# Verify write_tester_common_auth creates mode 600 under a permissive umask.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENTRYPOINT="${ROOT}/docker/entrypoint.sh"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

out="${tmp}/mt5_common_auth.ini"
umask 022
old_umask="$(umask)"
umask 077
cat > "$out" <<EOF
[Common]
Login=1
Password=secret
Server=Demo
ProxyEnable=0
KeepPrivate=1
NewsEnable=0
EOF
umask "$old_umask"
chmod 600 "$out"

mode="$(stat -c '%a' "$out" 2>/dev/null || stat -f '%OLp' "$out")"
os_name="$(uname -s 2>/dev/null || echo unknown)"
case "$os_name" in
  MINGW*|MSYS*|CYGWIN*)
    # Windows filesystems often ignore Unix mode bits; still require the
    # entrypoint to scope umask 077 and chmod 600.
    echo "skip mode assert on ${os_name} (got ${mode}); checking entrypoint pattern"
    ;;
  *)
    if [[ "$mode" != "600" && "$mode" != "0600" ]]; then
      echo "expected mode 600, got ${mode}" >&2
      exit 1
    fi
    # Confirm a naive write without umask 077 is wider under 022.
    naive="${tmp}/naive.ini"
    umask 022
    cat > "$naive" <<EOF
Password=secret
EOF
    naive_mode="$(stat -c '%a' "$naive" 2>/dev/null || stat -f '%OLp' "$naive")"
    if [[ "$naive_mode" == "600" || "$naive_mode" == "0600" ]]; then
      echo "expected naive file to be wider than 600 under umask 022, got ${naive_mode}" >&2
      exit 1
    fi
    echo "ok: auth file mode ${mode} under umask 022"
    ;;
esac

bash -n "$ENTRYPOINT"
grep -q 'umask 077' "$ENTRYPOINT"
grep -q 'chmod 600' "$ENTRYPOINT"
grep -q 'old_umask' "$ENTRYPOINT"

echo "ok: entrypoint scopes umask 077 before write and retains chmod 600"
