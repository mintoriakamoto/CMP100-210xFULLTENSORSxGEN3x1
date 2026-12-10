#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# cmp100-unlock installer: builds the hook for the running kernel, derives the
# signed-ACR payloads from your stock firmware (verified by hash), installs the
# unlock script + systemd unit, and (optionally) enables it at boot.
#
#   sudo ./install.sh              install + enable boot unit
#   sudo ./install.sh --no-enable  install only
#   sudo ./install.sh --run        install, enable, and unlock right now
#   ./install.sh --dry-run         run every check, print what would change, change nothing
#                                  (also CMP100_DRY_RUN=1; combines with the flags above)
#   ./install.sh --help            show this text
set -Eeuo pipefail
for a in "$@"; do case $a in -h|--help) sed -n '3,12p' "$0"; exit 0;; esac; done

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
STATE_DIR=/var/lib/cmp100-unlock
LIB_DIR=/usr/lib/cmp100-unlock
CONF=/etc/cmp100-unlock.conf
FW_DIR=/lib/firmware/nvidia/gv100
FW_FECS=$FW_DIR/gr/fecs_sig.bin
FW_BL=$FW_DIR/acr/bl.bin
FW_UCODE=$FW_DIR/acr/ucode_load.bin
ENABLE=1; RUN=0; DRY_RUN=0
[[ -n ${CMP100_DRY_RUN-} && ${CMP100_DRY_RUN-} != 0 ]] && DRY_RUN=1
for a in "$@"; do case $a in --no-enable) ENABLE=0;; --run) RUN=1;; --dry-run) DRY_RUN=1;; *) echo "unknown arg $a" >&2; exit 2;; esac; done

TMP=$(mktemp -d); trap 'rm -rf -- "$TMP"' EXIT
log() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
# Dry run: every check still runs; each change is printed instead of made.
# Scratch work (payload derivation, test builds) goes to $TMP, which is removed.
plan() { printf '[dry-run] would %s\n' "$*"; }
act() { if (( DRY_RUN )); then plan "run: $*"; else "$@"; fi; }

if (( DRY_RUN )); then
    log 'DRY RUN: nothing on this system will be changed'
    [[ $EUID -eq 0 ]] || log 'note: not root; a real install must run as root'
else
    [[ $EUID -eq 0 ]] || die 'run as root'
fi
KVER=$(uname -r)

# ---- packages ----
missing=()
command -v make >/dev/null && command -v gcc >/dev/null || missing+=(build-essential)
[[ -d /lib/modules/$KVER/build ]] || missing+=("linux-headers-$KVER")
command -v busybox >/dev/null || missing+=(busybox)
command -v setpci >/dev/null || missing+=(pciutils)
command -v fuser >/dev/null || missing+=(psmisc)
command -v zstd >/dev/null || missing+=(zstd)
command -v python3 >/dev/null || missing+=(python3)
command -v nvidia-smi >/dev/null || die 'nvidia-smi not found: install the proprietary NVIDIA driver first (550.x tested)'
if [[ -r /proc/driver/nvidia/version ]]; then
    grep -q 'Open Kernel Module' /proc/driver/nvidia/version && die 'nvidia open kernel module detected: Volta needs the proprietary flavour (nvidia-driver-5xx, not -open)'
    log "nvidia: $(head -1 /proc/driver/nvidia/version | awk '{print $8}') (tested: 550.163.01)"
fi
if command -v mokutil >/dev/null && mokutil --sb-state 2>/dev/null | grep -q enabled; then
    log 'WARNING: Secure Boot is enabled; the unsigned hook will not load unless you sign it with your MOK'
fi
KGCC=$(grep -oE 'gcc-[0-9]+|gcc \(.*\) [0-9]+' /proc/version | grep -oE '[0-9]+' | head -1 || true)
if [[ -n $KGCC ]] && command -v "gcc-$KGCC" >/dev/null && [[ $(gcc -dumpversion | cut -d. -f1) != "$KGCC" ]]; then
    export CC=gcc-$KGCC; log "kernel built with gcc-$KGCC; using CC=$CC for the hook"
fi
if (( ${#missing[@]} )); then
    if (( DRY_RUN )); then
        command -v apt-get >/dev/null || die "install these packages then rerun: ${missing[*]}"
        plan "run: apt-get install -y ${missing[*]}"
        log 'dry run: steps that need these packages are skipped below'
    elif command -v apt-get >/dev/null; then
        log "installing: ${missing[*]}"
        DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
        die "install these packages then rerun: ${missing[*]}"
    fi
fi

# ---- GPUs ----
found=0
for d in /sys/bus/pci/devices/*; do
    [[ $(<"$d/vendor") == 0x10de ]] || continue
    case $(<"$d/device") in 0x1d84|0x1df4) log "found CMP 100-210 $(basename "$d") ($(<"$d/device"))"; found=1;; esac
done
(( found )) || die 'no CMP 100-210 (10de:1d84 / 10de:1df4) on this machine'

# ---- firmware (decompress .zst if needed, snapshot stock) ----
# A dry run derives the payloads from what a real install would snapshot: the
# saved stock copy if present, else the active firmware, copied into $TMP.
STOCK_SRC=$STATE_DIR/stock
if (( DRY_RUN )) && [[ ! -f $STATE_DIR/stock/ucode_load.bin ]]; then STOCK_SRC=$TMP/stock; mkdir -p "$STOCK_SRC"; fi
for f in "$FW_FECS" "$FW_BL" "$FW_UCODE"; do
    if [[ ! -e $f && -f $f.zst ]]; then
        if (( DRY_RUN )); then
            plan "decompress $f.zst to $f"
            if command -v zstd >/dev/null && [[ $STOCK_SRC == "$TMP"/* ]]; then zstd -qdcf "$f.zst" > "$STOCK_SRC/${f##*/}"; fi
            continue
        fi
        zstd -dcf "$f.zst" > "$f"; chmod 644 "$f"; log "decompressed $f"
    fi
    [[ -f $f ]] || die "missing $f (apt install linux-firmware)"
    if [[ $STOCK_SRC == "$TMP"/* ]]; then cp "$(readlink -f "$f")" "$STOCK_SRC/${f##*/}"; fi
done
act install -d -m 0755 "$STATE_DIR/stock" "$LIB_DIR/payloads" "$LIB_DIR/src"
if [[ ! -f $STATE_DIR/stock/ucode_load.bin ]]; then
    act install -m 0644 "$(readlink -f "$FW_FECS")" "$STATE_DIR/stock/fecs_sig.bin"
    act install -m 0644 "$(readlink -f "$FW_BL")" "$STATE_DIR/stock/bl.bin"
    act install -m 0644 "$(readlink -f "$FW_UCODE")" "$STATE_DIR/stock/ucode_load.bin"
    (( DRY_RUN )) || log "saved stock firmware to $STATE_DIR/stock"
fi

# ---- payloads (hash-checked derivation from stock) ----
if (( DRY_RUN )) && ! command -v python3 >/dev/null; then
    log 'dry run: python3 missing; payload hash check skipped'
elif (( DRY_RUN )) && [[ ! -f $STOCK_SRC/ucode_load.bin || ! -f $STOCK_SRC/fecs_sig.bin || ! -f $STOCK_SRC/bl.bin ]]; then
    log 'dry run: zstd missing; payload hash check skipped'
else
    python3 "$ROOT/tools/build_payloads.py" \
        --fecs "$STOCK_SRC/fecs_sig.bin" --bl "$STOCK_SRC/bl.bin" \
        --ucode "$STOCK_SRC/ucode_load.bin" --output "$TMP/payloads" \
        || die 'payload build failed: your stock firmware is not the tested version (see docs/PREREQUISITES.md, "Firmware baseline")'
fi

# ---- hook ----
# A dry run test-builds in $TMP/src so the vermagic check still runs.
HOOK_SRC=$LIB_DIR/src
if (( DRY_RUN )); then
    plan "run: cp -r $ROOT/src/. $LIB_DIR/src/ and build the hook there"
    HOOK_SRC=$TMP/src; mkdir -p "$HOOK_SRC"
fi
if (( DRY_RUN )) && (( ${#missing[@]} )); then
    log "dry run: hook test build skipped (needs ${missing[*]})"
else
    if (( DRY_RUN )); then log "test-building gv100_nouveau_acr_hook for $KVER in $HOOK_SRC (scratch)"
    else log "building gv100_nouveau_acr_hook for $KVER"; fi
    cp -r "$ROOT/src/." "$HOOK_SRC/"
    make -C "$HOOK_SRC" clean >/dev/null
    make -C "$HOOK_SRC" ${CC:+CC=$CC} >/dev/null
    [[ $(modinfo -F vermagic "$HOOK_SRC/gv100_nouveau_acr_hook.ko") == "$KVER "* ]] || die 'built hook vermagic mismatch'
fi

# ---- install ----
act install -m 0644 "$TMP"/payloads/*.bin "$LIB_DIR/payloads/"
act install -m 0644 "$LIB_DIR/src/gv100_nouveau_acr_hook.ko" "$LIB_DIR/"
act install -m 0755 "$ROOT/sbin/cmp100-unlock" /usr/local/sbin/cmp100-unlock
act install -m 0755 "$ROOT/tools/cmp100-bench" /usr/local/bin/cmp100-bench
act install -m 0755 "$ROOT/tools/cmp100-pcie-bw" /usr/local/bin/cmp100-pcie-bw
act install -m 0755 "$ROOT/tools/cmp100-verify" /usr/local/bin/cmp100-verify
# Optional HBM memory-clock helper (CMP100_HBM=877). Links against the driver's
# libnvidia-ml.so.1 directly, so it needs no -dev package; skipped if the NVIDIA
# runtime library is absent or the compile fails.
nvml_link=()
for d in /usr/lib/x86_64-linux-gnu /usr/lib64 /usr/lib /lib/x86_64-linux-gnu; do
    if [[ -e $d/libnvidia-ml.so ]]; then nvml_link=(-lnvidia-ml); break
    elif [[ -e $d/libnvidia-ml.so.1 ]]; then nvml_link=(-l:libnvidia-ml.so.1); break; fi
done
if (( ${#nvml_link[@]} )) && \
   ${CC:-gcc} -O2 -std=c11 -Wall -Wextra -o "$TMP/cmp100-memclk" "$ROOT/tools/cmp100-memclk.c" "${nvml_link[@]}" 2>/dev/null; then
    act install -m 0755 "$TMP/cmp100-memclk" /usr/local/bin/cmp100-memclk
    log 'built cmp100-memclk (optional HBM 877 MHz lever; enable with CMP100_HBM=877)'
else
    log 'note: cmp100-memclk not built (libnvidia-ml missing); the optional CMP100_HBM lever is unavailable'
fi
act install -m 0644 "$ROOT/systemd/cmp100-unlock.service" /etc/systemd/system/
act install -m 0644 "$ROOT/modprobe.d/cmp100-unlock.conf" /etc/modprobe.d/cmp100-unlock.conf
[[ -e $CONF ]] || act install -m 0644 "$ROOT/cmp100-unlock.conf" "$CONF"
sha() { sha256sum "$1" | awk '{print $1}'; }
if (( DRY_RUN )); then
    plan "write $STATE_DIR/manifest.env (mode 0600) with the SHA-256 of the stock firmware, the payloads and the hook"
else
cat > "$STATE_DIR/manifest.env" <<EOF
STOCK_FECS_SHA=$(sha "$STATE_DIR/stock/fecs_sig.bin")
STOCK_BL_SHA=$(sha "$STATE_DIR/stock/bl.bin")
STOCK_UCODE_SHA=$(sha "$STATE_DIR/stock/ucode_load.bin")
CUSTOM_FECS_SHA=$(sha "$LIB_DIR/payloads/fecs_sig.candidate-c-504.bin")
CUSTOM_BL_SHA=$(sha "$LIB_DIR/payloads/bl.load-candidate-c.bin")
CUSTOM_UCODE_SHA=$(sha "$LIB_DIR/payloads/ucode_load.tensor-success-lsb-restore.bin")
PCIE_POLICY_UCODE_SHA=$(sha "$LIB_DIR/payloads/ucode_load.pcie-policy-88610-1.bin")
PCIE_VECTOR_UCODE_SHA=$(sha "$LIB_DIR/payloads/ucode_load.pcie-vector-8872c-6.bin")
HOOK_SHA=$(sha "$LIB_DIR/gv100_nouveau_acr_hook.ko")
HOOK_KVER=$KVER
EOF
chmod 0600 "$STATE_DIR/manifest.env"
fi

# ---- disable legacy CmpUnlocker units if present (would double-run) ----
for u in cmp100-tensor-unlock.service cmp100-pcie-gen2.service cmp100-firmware-prepare.service; do
    if systemctl list-unit-files "$u" 2>/dev/null | grep -q "^$u"; then
        if (( DRY_RUN )); then plan "run: systemctl disable $u (legacy unit)"; continue; fi
        systemctl disable "$u" >/dev/null 2>&1 || true; log "disabled legacy $u"
    fi
done
# nouveau must never autoload; nvidia_drm must not grab the card before the unit.
act systemctl daemon-reload
if (( ENABLE )); then
    if (( DRY_RUN )); then plan 'run: systemctl enable cmp100-unlock.service'
    else systemctl enable cmp100-unlock.service >/dev/null; log 'enabled cmp100-unlock.service (runs once at boot)'; fi
fi

# ---- warnings ----
if systemctl is-enabled display-manager.service >/dev/null 2>&1 || [[ $(systemctl get-default) == graphical.target ]]; then
    cat <<'EOF'

WARNING: a display manager / graphical.target is enabled. The unlock unit is
ordered before display-manager.service, so boot-time runs are fine, but any
manual run while a desktop holds the GPU will be refused. For a dedicated
compute box: sudo systemctl set-default multi-user.target
EOF
fi
if (( DRY_RUN )); then
    (( RUN )) && plan 'run: systemctl start cmp100-unlock.service (preview it with: sudo cmp100-unlock --dry-run)'
    log 'dry run complete: nothing was changed'
    exit 0
fi
cat <<EOF

Installed. Status (read-only):   sudo cmp100-unlock status
Verify the whole host:           sudo cmp100-verify
Apply now (GPUs must be idle):   sudo systemctl start cmp100-unlock; journalctl -u cmp100-unlock -b
Benchmark tensor cores:          cmp100-bench
PCIe bandwidth (Gen3 ~0.8 GB/s): cmp100-pcie-bw
Logs:                            /var/log/cmp100-unlock/
Config:                          $CONF
EOF
if (( RUN )); then systemctl start cmp100-unlock.service; journalctl -u cmp100-unlock.service -b --no-pager -o cat; fi
