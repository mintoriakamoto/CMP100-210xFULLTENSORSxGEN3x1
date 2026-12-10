#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Usage: sudo ./uninstall.sh [--purge]
#        ./uninstall.sh --dry-run [--purge]   (or CMP100_DRY_RUN=1) print what would change, change nothing
set -Eeuo pipefail
DRY_RUN=0
[[ -n ${CMP100_DRY_RUN-} && ${CMP100_DRY_RUN-} != 0 ]] && DRY_RUN=1
args=()
for a in "$@"; do if [[ $a == --dry-run ]]; then DRY_RUN=1; else args+=("$a"); fi; done
set -- "${args[@]}"
act() { if (( DRY_RUN )); then printf '[dry-run] would run: %s\n' "$*"; else "$@"; fi; }
(( DRY_RUN )) || [[ $EUID -eq 0 ]] || { echo 'run as root' >&2; exit 1; }
act systemctl disable --now cmp100-unlock.service 2>/dev/null || true
act rm -f /etc/systemd/system/cmp100-unlock.service /usr/local/sbin/cmp100-unlock /usr/local/bin/cmp100-bench /usr/local/bin/cmp100-pcie-bw /usr/local/bin/cmp100-memclk /etc/modprobe.d/cmp100-unlock.conf
act systemctl daemon-reload
S=/var/lib/cmp100-unlock
if [[ -f $S/stock/ucode_load.bin ]]; then
    # Put stock firmware back in case an interrupted run left a payload active.
    act cp -f $S/stock/fecs_sig.bin "$(readlink -f /lib/firmware/nvidia/gv100/gr/fecs_sig.bin)"
    act cp -f $S/stock/bl.bin "$(readlink -f /lib/firmware/nvidia/gv100/acr/bl.bin)"
    act cp -f $S/stock/ucode_load.bin "$(readlink -f /lib/firmware/nvidia/gv100/acr/ucode_load.bin)"
fi
act rm -rf /usr/lib/cmp100-unlock
[[ ${1:-} == --purge ]] && act rm -rf "$S" /etc/cmp100-unlock.conf /var/log/cmp100-unlock
if (( DRY_RUN )); then echo 'dry run complete: nothing was changed.'; exit 0; fi
echo 'cmp100-unlock removed. Cards return to stock on next reboot.'
