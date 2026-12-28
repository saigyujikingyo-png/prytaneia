#!/usr/bin/env bash
# Linux synthetic replay only. With --stdin use the question stream from another lab.
set -euo pipefail
umask 077
root="$(dirname "$(realpath "$0")")"
lab() {
    bwrap --unshare-all --new-session --die-with-parent \
        --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
        --symlink usr/bin /bin --tmpfs /lab \
        --ro-bind "$root/field_checks.py" /lab/field_checks.py \
        --ro-bind "$root/isolated_run.py" /lab/isolated_run.py \
        --ro-bind "$root/../../office_hestia.py" /lab/office_hestia.py \
        --remount-ro /lab --clearenv --chdir /lab --setenv LANG C.UTF-8 \
        /usr/bin/python3 -ISB /lab/isolated_run.py
}
if [ "$#" -eq 0 ]; then
    /usr/bin/python3 -ISB "$root/counterexamples.py" inputs | lab | \
        /usr/bin/python3 -ISB "$root/counterexamples.py" score
elif [ "$#" -eq 1 ] && [ "$1" = "--stdin" ]; then
    lab
else
    exit 64
fi
