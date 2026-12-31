#!/bin/bash
# Disposable public fixtures only. No project mount, connector, network or fallback.
set -euo pipefail
umask 077
ulimit -c 0
ulimit -f 8192
cd -- "$(dirname -- "$(realpath -- "$0")")"
case "${1:-}" in ""|--prompt|--replay|--baseline) ;; *) exit 2;; esac
(( $# < 2 )) || exit 2
py=$(readlink -e /usr/bin/python3)
[[ $py =~ ^/usr/bin/python3\.[0-9]+$ ]] || exit 2
inputs=(central.py office_{business_scope,files,storage,result_tables,views,view_effects}.py
        test_office_views.py qa_tool_receipts.py)
if [[ ${1:-} == --baseline ]]; then inputs+=(test_office_view_effects.py); fi
mounts=()
for f in "${inputs[@]}"; do
  [[ -f "$f" && ! -L "$f" ]] || { echo "Require public fixture $f" >&2; exit 2; }
  mounts+=(--ro-bind "$PWD/$f" "/suite/$f")
done
[[ ${1:-} == --replay ]] || exec </dev/null
exec /usr/bin/timeout -k 2 30 /usr/bin/bwrap --unshare-all --die-with-parent --new-session \
  --cap-drop ALL --clearenv --setenv LANG C.UTF-8 --setenv TMPDIR /tmp \
  --ro-bind "$py" "$py" --ro-bind /usr/lib /usr/lib --ro-bind /usr/lib64 /usr/lib64 \
  --symlink usr/lib /lib --symlink usr/lib64 /lib64 --dev /dev --proc /proc --tmpfs /tmp \
  "${mounts[@]}" --chdir /suite --remount-ro / \
  -- "$py" -ISB /suite/qa_tool_receipts.py "$@"
